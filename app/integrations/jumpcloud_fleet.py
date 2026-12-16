"""Opt-in System Insights observations. No identity, compliance or freshness decisions."""

import re
from datetime import UTC, date

from app.integrations.base import parse_datetime

_ROOT = "/api/v2/systeminsights/"
_BOOT = {"mounts", "logical_drives"}
_GROUPS = {
    "battery": {"battery"},
    "chassis": {"chassis_info"},
    "vm": {"azure_instance_metadata"},
    "os": {"os_version"},
    "uptime": {"uptime"},
    "storage": _BOOT | {"disk_info"},
    "patches": {"patches"},
    "encryption": _BOOT | {"disk_encryption", "bitlocker_info"},
    "secure_boot": {"secureboot"},
    "system_integrity": {"sip_config"},
    "windows_security": {"windows_security_center"},
}
SECURITY_GROUPS = {"encryption", "secure_boot", "system_integrity", "windows_security"}
MODULE_PATHS = {group: {_ROOT + name for name in names} for group, names in _GROUPS.items()}


def _number(value, maximum=2**63 - 1):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= maximum else None


def _text(value):
    if isinstance(value, str) and len(value) <= 96 and value.isprintable():
        value = value.strip()
        if value.lower() not in ("", "unknown", "undefined", "n/a", "none", "not specified"):
            return value
    return None


def _time(row):
    value = row.get("collection_time")
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed:
        try:
            return parsed.astimezone(UTC)
        except OverflowError:
            pass
    return None


def _observed(facts, rows):
    result = {key: value for key, value in facts.items() if value is not None}
    # A newer reading must not make an older component of a summary appear fresh.
    dates = [row["at"] for row in rows]
    if result and dates and all(dates):
        result["collected_at"] = min(dates).isoformat().replace("+00:00", "Z")
    return result


def _hardware(name, row):
    if name in ("secureboot", "sip_config"):
        value = row.get("secure_boot" if name == "secureboot" else "enabled")
        return {"enabled": bool(value) if type(value) in (int, float) and value in (0, 1) else None}
    if name == "windows_security_center":
        return {key: _text(row.get(key)) for key in ("firewall", "antivirus", "autoupdate")}
    if name == "battery":
        maximum = _number(row.get("max_capacity")) or None
        design = _number(row.get("designed_capacity")) or None
        return {
            "health": _text(row.get("health")), "condition": _text(row.get("condition")),
            "cycle_count": _number(row.get("cycle_count")), "max_capacity": maximum,
            "designed_capacity": design,
            "retention_percent": round(100 * maximum / design, 1) if maximum and design else None,
        }
    if name == "chassis_info":
        return {key: _text(row.get(key)) for key in ("chassis_types", "manufacturer", "model")}
    if name == "azure_instance_metadata":
        size = _text(row.get("vm_size"))
        return {"provider": "Azure", "vm_size": size} if size or _text(row.get("vm_id")) else {}
    if name == "uptime":
        return {"total_seconds": _number(row.get("total_seconds"))}
    facts = {key: _text(row.get(key)) for key in ("platform", "version", "build")}
    facts["patch"] = _number(row.get("patch"))
    installed = _text(row.get("install_date"))
    if installed:
        try:
            facts["install_date"] = date.fromisoformat(installed).isoformat()
        except ValueError:
            pass
    return facts


def _physical(rows):
    disks = {}
    # Never add an index-only record to a set keyed by device IDs: it could be a repeat.
    field = "index" if all(row["index"] is not None for row in rows) else "id"
    for row in rows:
        size, key = row["size"], row[field]
        if not size or (key is None and len(rows) > 1) or disks.setdefault(key, size) != size:
            return None
    return _number(sum(disks.values())) or None


def _boot_capacity(row):
    if "blocks_size" in row:
        unit = _number(row.get("blocks_size")) or 0
        total = _number((_number(row.get("blocks")) or 0) * unit)
        available = _number(row.get("blocks_available"))
        free = available * unit if available is not None else None
    else:
        total, free = _number(row.get("size")), _number(row.get("free_space"))
    if not total:
        return {}
    result = {"boot_total_bytes": total}
    if free is not None and free <= total:
        result["boot_free_bytes"] = free
    return result


def _storage(disks, boot):
    physical = _physical(disks)
    facts = {"physical_bytes": physical}
    rows = disks if physical else []
    capacity = boot[0]["capacity"] if boot else {}
    if capacity and all(row["capacity"] == capacity for row in boot):
        facts.update(capacity)
        rows = rows + boot
    return _observed(facts, rows)


def _bitlocker(row):
    conversion = _number(row.get("conversion_status"), 5)
    protection = _number(row.get("protection_status"), 1)
    percent = _number(row.get("percentage_encrypted"), 100)
    # Win32_EncryptableVolume conversion and protection are independent (e.g. suspended).
    status = {0: "unencrypted", 1: "encrypted", 2: "in_progress", 3: "in_progress",
              4: "paused", 5: "paused"}.get(conversion, "unknown")
    if conversion == 1 and protection == 0:
        status = "unprotected"
    if ((conversion == 0 and (protection == 1 or percent not in (None, 0)))
            or (conversion == 1 and percent not in (None, 100))):
        status = "conflicting"
    return {"status": status, "protected": bool(protection) if protection is not None else None,
            "percentage_encrypted": percent}


def _disk_encryption(row):
    flag = _number(row.get("encrypted"), 1)
    label = row.get("encryption_status")
    state = {0: "unencrypted", 1: "encrypted"}.get(flag)
    if label not in (None, ""):
        status = {"encrypted": "encrypted", "not encrypted": "unencrypted",
                  "unencrypted": "unencrypted", "encrypting": "in_progress",
                  "decrypting": "in_progress"}.get((_text(label) or "").lower(), "unknown")
        if state and status in ("encrypted", "unencrypted") and state != status:
            status = "conflicting"
        return {"status": status}
    return {"status": state or "unknown"}


def _encryption(sources, boot):
    # Drive letters and mount device paths are transient join keys, never output fields.
    keys = set.intersection(*(row["keys"] for row in boot)) if boot else set()
    readings = sources.get("disk_encryption", []) + sources.get("bitlocker_info", [])
    if not readings:
        return {}
    matched = [row for row in readings if row["key"] in keys]
    selected = matched or readings
    statuses = {row["facts"]["status"] for row in selected}
    if "conflicting" in statuses or len(statuses - {"unknown"}) > 1:
        status = "conflicting"
    elif "unknown" in statuses:
        status = "unknown"
    else:
        status = statuses.pop()
    result = {"scope": "system_volume" if matched else "reported_volumes", "status": status}
    for field in ("protected", "percentage_encrypted"):
        values = {row["facts"][field] for row in selected if field in row["facts"]}
        if len(values) == 1:
            result[field] = values.pop()
        elif len(values) > 1:
            result["status"] = "conflicting"
    return _observed(result, selected + (boot if matched else []))


def _project(name, row):
    """Discard raw rows at the page boundary, retaining only the inputs to each reduction."""
    if name == "patches":
        hotfix = _text(row.get("hotfix_id"))
        return {"hotfix": hotfix.upper()} if hotfix and re.fullmatch(r"KB[0-9]{4,10}", hotfix, re.IGNORECASE) else None
    if name in _BOOT:
        if name == "mounts" and (
            row.get("path") != "/" or row.get("type") in ("devfs", "autofs", "tmpfs")
        ):
            return None
        if name == "logical_drives" and (
            _number(row.get("boot_partition")) != 1
            or (_text(row.get("type")) or "").lower() in ("removable", "removable disk", "cd-rom")
        ):
            return None
        fields = ("device", "device_alias") if name == "mounts" else ("device_id",)
        keys = {value.casefold() for field in fields if (value := _text(row.get(field)))}
        return {"keys": keys, "capacity": _boot_capacity(row)}
    if name == "disk_info":
        media = " ".join(_text(row.get(key)) or "" for key in ("type", "hardware_model", "name"))
        if re.search(r"removable|virtual|vmware|\busb\b|external|cd-rom", media, re.IGNORECASE):
            return None
        return {"size": _number(row.get("disk_size")), "id": _text(row.get("id")),
                "index": _number(row.get("disk_index"))}
    if name in ("disk_encryption", "bitlocker_info"):
        bitlocker = name == "bitlocker_info"
        key = _text(row.get("drive_letter" if bitlocker else "name")) or ""
        facts = _bitlocker(row) if bitlocker else _disk_encryption(row)
        return {"key": key.casefold(), "facts": facts}
    return {"facts": _hardware(name, row)}


def collect_sample(systems, name, row):
    item = _project(name, row)
    if item is not None:
        item["at"] = _time(row)
        systems.setdefault(row["system_id"], {}).setdefault(name, []).append(item)


def fetch_fleet(connector, client, settings: dict) -> dict[str, dict]:
    """Read each enabled source once; a failed page invalidates all dependent groups."""
    groups = {group: names for group, names in _GROUPS.items()
              if settings.get("fleet_security" if group in SECURITY_GROUPS else "fleet_hardware") is True}
    systems = connector.storage_samples if connector.share_storage else {}
    shared = {"mounts", "disk_info"} if connector.share_storage else set()
    deferred = False
    names = sorted(set().union(*groups.values()) - shared)
    offset = connector.fleet_offset % max(1, len(names))
    order = names[offset:] + names[:offset]
    for index, name in enumerate(order):
        path = _ROOT + name
        if path in connector.unavailable:
            continue
        if deferred:
            connector._unavailable(path, "Fleet observations deferred after rate limiting.")
            continue

        def collect(row, name=name):
            collect_sample(systems, name, row)

        _, status = connector._paged_array(
            client, settings, path,
            lambda code: f"Fleet observations unavailable (HTTP {code}).",
            consume=collect,
        )
        deferred = status == 429
        if deferred or (connector._fleet_limit and connector.fleet_requests >= connector._fleet_limit):
            # Rotate the starting source next run; never reuse a partial page.
            connector.fleet_next = (offset + index + 1) % len(names)
            if not deferred:
                for skipped in order[index + 1:]:
                    connector._unavailable(_ROOT + skipped, "Fleet request limit reached. Remaining observations deferred.")
                break

    result = {}
    for system_id, sources in systems.items():
        boot = sources.get("mounts", []) + sources.get("logical_drives", [])
        for group, names in groups.items():
            if MODULE_PATHS[group] & connector.unavailable:
                continue
            if group == "storage":
                facts = _storage(sources.get("disk_info", []), boot)
            elif group == "encryption":
                facts = _encryption(sources, boot)
            elif group == "patches":
                rows = sources.get("patches", [])
                if not rows:
                    continue
                ids = sorted({row["hotfix"] for row in rows})
                facts = _observed({"reported_hotfixes": len(ids),
                                   "hotfix_sample": ", ".join(ids[:10])}, rows)
            else:
                rows = sources.get(next(iter(names)), [])
                newest = max((row["at"] for row in rows if row["at"]), default=None)
                rows = [row for row in rows if row["at"] == newest]
                if not rows or any(row["facts"] != rows[0]["facts"] for row in rows):
                    continue
                facts = _observed(rows[0]["facts"], rows)
            if facts:
                result.setdefault(system_id, {})[group] = facts
    return result
