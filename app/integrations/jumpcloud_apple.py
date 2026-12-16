"""Read-only joins and allowlisted projections for the existing Apple MDM sweep."""

import re
from collections import defaultdict
from datetime import UTC

from app.integrations.base import parse_datetime


def _key(value: object) -> str:
    if not isinstance(value, str):
        return ""
    key = value.strip().casefold()
    if key in {"unknown", "null", "none", "n/a", "not available"} or not key.strip("0-"):
        return ""
    return key


def match_devices(systems: list[dict], devices: list[dict], warnings: list[str], *,
                  report_unpaired: bool, states: dict[str, str] | None = None) -> dict[str, dict]:
    """Require consistent, one-to-one evidence across all MDM configurations."""
    if not devices:
        return {}
    index = defaultdict(set)
    for i, device in enumerate(devices):
        for field in ("serialNumber", "udid", "id"):
            if key := _key(device.get(field)):
                index[field, key].add(i)

    claimed = defaultdict(list)
    ambiguous = []
    for system in systems:
        mdm = system.get("mdm")
        internal = mdm.get("internal") if isinstance(mdm, dict) else None
        internal = internal if isinstance(internal, dict) else {}
        serial = _key(system.get("serialNumber"))
        udid = _key(system.get("udid")) or _key(internal.get("udid"))
        # The v1 fixture uses a UDID here; never assume it is exclusively a v2 ID.
        reference = _key(internal.get("deviceId"))
        keys = (("serialNumber", serial), ("udid", udid), ("id", reference), ("udid", reference))
        matches = [index[key] for key in keys if key in index]
        if not matches:
            continue
        candidates = set.intersection(*matches)
        # An explicit reference to an inactive record must not override a current enrollment.
        if any(devices[i].get("enrolled") is True for rows in matches for i in rows):
            candidates = {i for i in candidates if devices[i].get("enrolled") is not False}
        if len(candidates) != 1:
            ambiguous.append(system["_id"])
            continue
        i = candidates.pop()
        if any(value and _key(devices[i].get(field)) not in ("", value)
               for field, value in (("serialNumber", serial), ("udid", udid))):
            ambiguous.append(system["_id"])
            continue
        claimed[i].append(system["_id"])

    paired = {}
    for i, ids in claimed.items():
        if len(ids) == 1:
            paired[ids[0]] = devices[i]
        else:
            ambiguous.extend(ids)
    if states is not None:
        states.update(dict.fromkeys(ambiguous, "ambiguous"))
        for system_id, device in paired.items():
            enrolled = device.get("enrolled")
            if isinstance(enrolled, bool):
                states[system_id] = "enrolled" if enrolled else "not enrolled"
    if ambiguous:
        warnings.append(f"Apple MDM: {len(ambiguous)} ambiguous or conflicting system matches "
                        f"skipped. System IDs: {', '.join(ambiguous)}")
    if report_unpaired and len(devices) > len(paired):
        warnings.append(f"Apple MDM: {len(devices) - len(paired)} unpaired device records.")
    return paired


def _timestamp(value: object) -> str | None:
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed:
        try:
            return parsed.astimezone(UTC).isoformat()
        except OverflowError:
            return None
    return None


def expiry(enrollments: list[dict]) -> dict[str, str]:
    """Report the earliest valid expiration of each kind, without configuration IDs."""
    result = {}
    for field, name in (("apnsCertExpiry", "apns_cert_expiry"),
                        ("depAccessTokenExpiry", "dep_access_token_expiry")):
        dates = [_timestamp(row.get(field)) for row in enrollments]
        if first := min(filter(None, dates), default=None):
            result[name] = first
    return result


def capacity_gb(value: object) -> float | None:
    # DeviceInformation reports GB. Never guess units for implausible byte counts.
    if type(value) in (int, float) and 0 < value <= 65536:
        return round(value, 1)
    return None


def facts(device: dict, *, security: bool) -> dict:
    info = device.get("deviceInformation") or {}
    status = device.get("securityInfo")
    status = status if isinstance(status, dict) else {}
    flags = {
        "enrolled": device.get("enrolled"), "dep_registered": device.get("depRegistered"),
        "supervised": info.get("isSupervised"), "apple_silicon": info.get("isAppleSilicon"),
        "enrolled_via_dep": status.get("enrolledViaDep"),
        "user_enrollment": status.get("isUserEnrollment"),
        "user_approved_enrollment": status.get("userApprovedEnrollment"),
    }
    if security:
        flags["filevault_enabled"] = status.get("filevaultEnabled")
        flags["passcode_compliant"] = status.get("passcodeCompliant")
    result = {name: value for name, value in flags.items() if isinstance(value, bool)}
    if created := _timestamp(device.get("createdAt")):
        result["created_at"] = created
    for name, value in (("mdm_os_family", device.get("mdmOsFamily")),
                        ("model_number", info.get("modelNumber")),
                        ("os_build", info.get("osBuildVersion"))):
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ /-]{0,63}", value):
            result[name] = value.strip()
    # Apple DeviceInformation reports GB. Reject implausible byte counts, never guess units.
    total = capacity_gb(info.get("deviceCapacity"))
    available = info.get("availableDeviceCapacity")
    if total is not None:
        result["capacity_gb"] = total
    if type(available) in (int, float) and 0 <= available <= result.get("capacity_gb", 65536):
        result["available_capacity_gb"] = available
    return result
