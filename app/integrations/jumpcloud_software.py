"""On-demand JumpCloud software evidence. A deployment is not an observed install."""

import json
import re
from datetime import UTC

import httpx

from app.integrations.base import parse_datetime

_PLATFORMS = {"apps": "macOS", "programs": "Windows", "linux_packages": "Linux"}
_SOFTWARE = "/api/v2/softwareapps"


def _key(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def _text(value):
    if isinstance(value, str):
        value = value.strip()
        if 0 < len(value) <= 256 and value.isprintable() and not re.search(r"[/\\@]", value):
            return value
    return None


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError
    return value


def _time(value):
    parsed = parse_datetime(value) if isinstance(value, str) else None
    return parsed.astimezone(UTC) if parsed else None


class _Unavailable(Exception):
    pass


def _pages(get, path, limit=100):
    skip = 0
    seen = set()
    while True:
        try:
            response = get(path, params={"limit": limit, "skip": skip})
        except ValueError:
            # Only the callback's ValueError signals budget exhaustion, not JSON decoding.
            raise _Unavailable("budget") from None
        except httpx.HTTPStatusError as exc:
            response = exc.response
        if response.status_code != 200:
            raise _Unavailable(f"http_{response.status_code}")
        page = response.json()
        if (not isinstance(page, list) or len(page) > limit
                or not all(isinstance(item, dict) for item in page)):
            raise ValueError
        if len(page) == limit:
            fingerprint = hash(json.dumps(page, sort_keys=True))
            if fingerprint in seen:
                raise ValueError
            seen.add(fingerprint)
        yield from page
        if len(page) < limit:
            return
        skip += limit


def _installs(get, selected, source):
    fields = ("bundle_identifier", "bundle_name", "display_name", "name") if source == "apps" else ("name",)
    for item in _pages(get, f"/api/v2/systeminsights/{source}", 1000):
        system = _id(item.get("system_id"))
        title = next((selected[k] for f in fields if (k := _key(item.get(f))) in selected), None)
        if not title:
            continue
        name = _text(item.get("name"))
        if source == "apps":
            identifier = _text(item.get("bundle_identifier")) or _text(item.get("bundle_name")) or name
            version = _text(item.get("bundle_short_version")) or _text(item.get("bundle_version"))
            publisher = None
        elif source == "programs":
            identifier = _text(item.get("identifying_number")) or name
            version = _text(item.get("version"))
            publisher = _text(item.get("publisher"))
        else:
            identifier = name
            version = _text(item.get("version"))
            vendor = item.get("maintainer_or_vendor")
            publisher = _text(vendor.partition("<")[0]) if isinstance(vendor, str) else None
        when = None if source == "linux_packages" else _time(item.get("collection_time"))
        yield {
            "title": title, "platform": _PLATFORMS[source], "system_id": system,
            "version": version, "publisher": publisher, "identifier": identifier,
            "collected_at": when.isoformat().replace("+00:00", "Z") if when else None,
            "deployment": None, "deployed_version": None,
        }


def _apps(get, selected):
    matches = {}
    for item in _pages(get, _SOFTWARE):
        app_id = _id(item.get("id"))
        settings = item.get("settings", [])
        if not isinstance(settings, list) or not all(isinstance(s, dict) for s in settings):
            raise ValueError
        title = next((selected[k] for s in settings if (k := _key(s.get("bundleId"))) in selected), None)
        title = title or selected.get(_key(item.get("displayName")))
        if not title:
            continue
        if app_id in matches:
            raise ValueError
        bundles = frozenset(_key(s["bundleId"]) for s in settings if s.get("bundleId"))
        matches[app_id] = title, bundles
    return matches


def _statuses(get, apps):
    result = {}
    for app_id, (title, bundles) in apps.items():
        for item in _pages(get, f"{_SOFTWARE}/{app_id}/statuses"):
            system = _id(item.get("systemId"))
            state = _text(item.get("state"))
            if item.get("softwareAppId", app_id) != app_id or not state:
                raise ValueError
            key = title, system, bundles
            when = _time(item.get("timestamp"))
            value = (when, state, _text(item.get("version")))
            previous = result.get(key)
            if previous and previous != value:
                if not when or not previous[0] or when == previous[0]:
                    raise ValueError  # No unambiguous latest status.
                if when < previous[0]:
                    continue
            result[key] = value
    return result


def fetch_installs(get, titles: list[str]) -> dict:
    """Read only selected titles, committing a source only after all its pages succeed."""
    selected = {_key(title): title.strip() for title in titles if _key(title)}
    rows, sources = [], {}
    if not selected:
        return {"rows": rows, "sources": sources}

    def read(source, collect):
        if "budget" in sources.values() or "http_429" in sources.values():
            sources[source] = "deferred"
            return None
        try:
            data = collect()
        except _Unavailable as exc:
            sources[source] = str(exc)
        except httpx.HTTPError:
            sources[source] = "network"
        except (ValueError, OverflowError):
            sources[source] = "invalid"
        else:
            sources[source] = "ok"
            return data

    for source in _PLATFORMS:
        rows.extend(read(source, lambda source=source: list(_installs(get, selected, source))) or [])
    apps = read("softwareapps", lambda: _apps(get, selected))
    if not apps:
        sources["statuses"] = "not_applicable" if apps == {} else "deferred"
    else:
        statuses = read("statuses", lambda: _statuses(get, apps)) or {}
        observed = set()
        by_device = {}
        for key in statuses:
            by_device.setdefault(key[:2], []).append(key)
        for row in rows:
            candidates = by_device.get((row["title"], row["system_id"]), [])
            matches = [key for key in candidates if not key[2] or (
                row["platform"] == "macOS" and _key(row["identifier"]) in key[2]
            )]
            if len(matches) == 1:
                observed.add(matches[0])
                _, row["deployment"], row["deployed_version"] = statuses[matches[0]]
        for key, (_, state, version) in statuses.items():
            title, system, _ = key
            if key not in observed:
                rows.append({
                    "title": title, "system_id": system, "platform": None, "version": None,
                    "identifier": None, "publisher": None, "collected_at": None,
                    "deployment": state, "deployed_version": version,
                })
    return {"rows": rows, "sources": sources}
