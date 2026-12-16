"""Optional JumpCloud observations. Absence never establishes a healthy device."""

from datetime import timedelta

from sqlalchemy import select

from app.integrations.base import parse_datetime
from app.models import Asset, ComputerDetail, SyncRun, as_utc, utcnow
from app.services.export import _csv_line
from app.services.jumpcloud_scope import FLEET_LIMITS

HARDWARE = {"battery", "storage", "chassis", "vm", "os", "uptime", "patches"}
APPLE_SECURITY = {"filevault_enabled", "passcode_compliant"}


def due(db, integration_id, settings, connector):
    """A skipped core run must not postpone the next hardware refresh."""
    enabled = [key for key in ("fleet_hardware", "fleet_security") if settings.get(key)]
    if not enabled:
        return False
    hours = settings.get("fleet_interval_hours", FLEET_LIMITS["fleet_interval_hours"][0])
    recent = db.scalar(select(SyncRun.summary).where(
        SyncRun.integration_id == integration_id, SyncRun.status == "success",
    ).order_by(SyncRun.finished_at.desc(), SyncRun.id.desc()).limit(1))
    previous = (recent or {}).get("fleet", {})
    connector.last_fleet_check = previous.get("last_checked_at")
    if previous.get("enabled") != enabled or previous.get("partial"):
        connector.fleet_offset = previous.get("next_source", 0)
        return True
    last = parse_datetime(connector.last_fleet_check)
    return last is None or last <= utcnow() - timedelta(hours=hours)


def collect(connector, settings, summary, checked, now):
    """Finish all HTTP reads before the sync engine locks or writes inventory."""
    enabled = [key for key in ("fleet_hardware", "fleet_security") if settings.get(key)]
    readings = connector.fetch_fleet(settings) if checked else {}
    if enabled or settings.get("fleet_apple"):
        summary["fleet"] = {
            "enabled": enabled, "checked": checked, "requests": connector.fleet_requests,
            "apple_expiry": getattr(connector, "apple_expiry", {}),
            "last_checked_at": utcnow().isoformat() if checked else getattr(connector, "last_fleet_check", None),
            "next_source": connector.fleet_next,
            "partial": checked and (bool(connector.invalid_storage) or any(
                p.startswith("/api/v2/systeminsights/") for p in connector.unavailable
            )),
        }
    return {"connector": connector, "settings": settings, "readings": readings,
            "checked": checked, "now": now}


def clear_disabled(db, settings):
    """Also clear devices missing from the latest snapshot, including archived records."""
    devices = db.scalars(select(ComputerDetail).join(Asset).where(
        Asset.source == "jumpcloud", ComputerDetail.fleet.is_not(None)
    ).with_for_update())
    for detail in devices:
        retained = {}
        for key, group in (detail.fleet or {}).items():
            if key == "apple":
                if not settings.get("fleet_apple"):
                    continue
                if not settings.get("fleet_security"):
                    group = {**group, "facts": {k: v for k, v in group.get("facts", {}).items()
                                               if k not in APPLE_SECURITY}}
            elif not settings.get("fleet_hardware" if key in HARDWARE else "fleet_security"):
                continue
            retained[key] = group
        detail.fleet = retained or None


def merge(detail: ComputerDetail, system_id, connector, settings, readings, checked, now):
    """Keep the last complete observation on denial, truncation or absent evidence."""
    from app.integrations.jumpcloud_fleet import MODULE_PATHS

    now = as_utc(now)
    previous = detail.fleet or {}
    result = {}
    for group, paths in MODULE_PATHS.items():
        flag = "fleet_hardware" if group in HARDWARE else "fleet_security"
        if not settings.get(flag):
            continue
        prior = previous.get(group)
        if not checked:
            if prior:
                result[group] = prior
            continue
        facts = readings.get(system_id, {}).get(group)
        invalid_disk = group == "storage" and system_id in connector.invalid_storage
        if invalid_disk or (paths & connector.unavailable and not facts):
            result[group] = {**(prior or {}), "state": "unavailable"}
        elif facts:
            result[group] = _observation(facts, prior, now)
        elif prior:
            result[group] = {**prior, "state": "not_reported"}
    if settings.get("fleet_apple"):
        apple = getattr(connector, "apple_facts", {}).get(system_id)
        prior = previous.get("apple")
        if apple:
            result["apple"] = _observation(apple, prior, now)
        elif prior:
            denied = any(path.startswith("/api/v2/applemdms") for path in connector.unavailable)
            result["apple"] = {**prior, "state": "unavailable" if denied else "not_reported"}
    if "apple" in result and not settings.get("fleet_security"):
        result["apple"]["facts"] = {k: v for k, v in result["apple"].get("facts", {}).items()
                                    if k not in APPLE_SECURITY}
    if result != previous:
        detail.fleet = result or None
        # Refreshing only the fetch timestamp is not a hardware change.
        return any(
            (entry.get("facts"), entry.get("state")) != (
                previous.get(group, {}).get("facts"), previous.get(group, {}).get("state")
            ) for group, entry in result.items()
        ) or previous.keys() != result.keys()
    return False


def _observation(facts, prior, now):
    values = dict(facts)
    collected = parse_datetime(values.pop("collected_at", None))
    previous = parse_datetime((prior or {}).get("observed_at"))
    if collected and collected > now + timedelta(minutes=5):
        return {**(prior or {}), "state": "unknown"}
    if collected and previous and collected < previous:
        return {**prior, "state": "stale"}
    return {"facts": values, "observed_at": (collected or now).isoformat(),
            "state": "observed" if collected else "fetched"}


def visible(asset: Asset, *, admin: bool) -> dict:
    detail = asset.computer_detail
    if not detail or asset.source != "jumpcloud":
        return {}
    groups = {}
    for group, entry in (detail.fleet or {}).items():
        if not admin and group not in HARDWARE | {"apple"}:
            continue
        facts = dict(entry.get("facts", {}))
        if group == "apple" and not admin:
            for key in APPLE_SECURITY:
                facts.pop(key, None)
        observed = parse_datetime(entry.get("observed_at"))
        state = entry.get("state", "unknown")
        if observed and state in ("observed", "fetched") and (
            utcnow() - as_utc(observed) > timedelta(days=7)
            or (asset.custom_fields or {}).get("missing_upstream")
        ):
            state = "stale"
        if group == "storage" and facts.get("boot_total_bytes") and "boot_free_bytes" in facts:
            facts["used_percent"] = round(100 * (1 - facts["boot_free_bytes"] / facts["boot_total_bytes"]), 1)
        groups[group] = {"facts": facts, "state": state, "observed_at": observed}
    return groups


def csv_rows(groups: dict):
    yield _csv_line(["group", "state", "observed_at", "field", "value"])
    for name, group in groups.items():
        for key, value in (group["facts"] or {"": ""}).items():
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                value = "'" + value
            yield _csv_line([name, group["state"], group["observed_at"], key, value])
