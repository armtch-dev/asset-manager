"""JumpCloud connector (REST API v1/v2, ``x-api-key`` auth).

Devices come from ``GET /api/systems`` and users from ``GET /api/systemusers``,
both paginated with ``limit``/``skip`` against the response ``totalCount``.

Hardware detail (CPU, memory, storage, MACs, vendor/model) is NOT in the base
``/api/systems`` payload — for agent-managed devices (macOS/Windows/Linux) it is
enriched from the System Insights v2 list endpoints (``system_info``,
``disk_info``, ``interface_details``, ``mounts``), which return bare JSON arrays
paginated with ``limit``/``skip`` (no ``totalCount``; a short page ends the
sweep).

Mobile devices (iOS/iPadOS, and Android) have no JumpCloud agent, so System
Insights never covers them and ``/api/systems`` carries only ``os``/``version``/
``serialNumber``/``mdm`` for them — no model, storage, CPU, memory or MAC. Their
model / storage / Wi-Fi MAC come instead from the Apple MDM enrichment sweep:
``GET /api/v2/applemdms`` lists the MDM enrollments, then
``GET /api/v2/applemdms/{id}/devices`` lists each enrollment's managed devices
(``apple-mdm-device``: ``modelMarketingName``/``modelName``, ``deviceCapacity``
in GB, ``wifiMac``, ``osVersion``), joined back onto systems by serial/udid.

MDM-only (agentless) Macs sit in between: the base payload has os/hostname/
lastContact and the Apple MDM sweep supplies model/storage, but JumpCloud has
no CPU or memory source for them — System Insights requires the agent
(https://jumpcloud.com/support/system-insights) and Apple MDM's
DeviceInformation queries carry no RAM/CPU keys
(https://support.apple.com/guide/deployment/device-information-queries-depa9e8e14a4/web).
For Apple Silicon Macs the CPU is inferred from the marketing model name
("MacBook Air (15-inch, M4, 2025)" -> "Apple M4"); memory stays empty and a
run-log info line counts the MDM-only Macs.

Device->user bindings resolve from ``primarySystemUser`` in the base payload
(zero extra calls) with a per-system fallback to the direct-association graph
endpoint — see ``_fetch_bindings`` for the full decision record.

All enrichment sweeps degrade gracefully: when an endpoint is disabled or
forbidden (401/402/403/404) devices still sync with whatever the base payload
carries and a warning is queued for the sync run log (see ``pop_warnings``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx

from app.integrations.apple_models import prettify_apple_model
from app.integrations.base import (
    CONNECTORS,
    ExternalDevice,
    ExternalUser,
    bytes_to_gb,
    get_with_retry,
    guess_category,
    looks_like_mac,
    parse_datetime,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://console.jumpcloud.com"
PAGE_SIZE = 100
TIMEOUT = 30.0
MAX_MACS = 8

SYSTEM_INFO_PATH = "/api/v2/systeminsights/system_info"
DISK_INFO_PATH = "/api/v2/systeminsights/disk_info"
INTERFACE_DETAILS_PATH = "/api/v2/systeminsights/interface_details"
MOUNTS_PATH = "/api/v2/systeminsights/mounts"

#: Apple MDM enrichment (mobile model/storage/Wi-Fi MAC). List the enrollments,
#: then each enrollment's managed devices.
APPLE_MDMS_PATH = "/api/v2/applemdms"

#: os / osFamily substrings that identify an Apple platform (brand "Apple").
_APPLE_OS_HINTS = ("ios", "ipados", "macos", "mac os", "tvos", "watchos")

#: os / osFamily substrings that identify a Mac (for the MDM-only info line;
#: iPhones/iPads are excluded on purpose — they can never run the agent).
_MAC_OS_HINTS = ("macos", "mac os")

#: Pseudo-filesystems in the mounts table that never represent real storage.
_IGNORED_MOUNT_TYPES = ("devfs", "autofs")

_HEX_DIGITS = set("0123456789abcdef")

#: Apple Silicon designator in a marketing model name: "M1".."M5", optionally
#: followed by Pro/Max/Ultra, as a whole word ("M4400" never matches).
_APPLE_SILICON_RE = re.compile(r"\b(M[1-5](?:\s+(?:Pro|Max|Ultra))?)\b")


def _clean(value: object) -> str | None:
    """Strip an insights string value; None when absent/blank."""
    text = str(value).strip() if value is not None else ""
    return text or None


def _normalize_mac(value: object) -> str | None:
    """Normalize a MAC to lowercase colon-separated; None for blank/zero/junk."""
    if not value:
        return None
    digits = str(value).strip().lower().replace(":", "").replace("-", "").replace(".", "")
    if len(digits) != 12 or not set(digits) <= _HEX_DIGITS or digits == "0" * 12:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def _mac_addresses(item: dict) -> list[str]:
    macs: list[str] = []
    for iface in item.get("networkInterfaces") or []:
        address = iface.get("address") or ""
        family = (iface.get("family") or "").lower()
        if (family == "mac" or looks_like_mac(address)) and address and address not in macs:
            macs.append(address)
    return macs


def _insights_denied_warning(status_code: int) -> str:
    return (
        f"System Insights unavailable (HTTP {status_code}) — "
        "CPU/memory/storage/MACs not synced. "
        "Enable System Insights in JumpCloud."
    )


def _apple_mdm_denied_warning(status_code: int) -> str:
    return (
        f"Apple MDM device details unavailable (HTTP {status_code}) — "
        "model/storage/Wi-Fi MAC for iPhones/iPads not synced. "
        "Grant the API key MDM read access in JumpCloud."
    )


def _bindings_denied_warning(status_code: int) -> str:
    return (
        f"Device-user bindings unavailable (HTTP {status_code}) — "
        "assignments not synced. Grant the API key read access to "
        "system-user associations in JumpCloud."
    )


def _infer_apple_silicon_cpu(model: str | None) -> str | None:
    """Infer the CPU from an Apple Silicon marketing model name.

    Agentless (MDM-only) Macs have no System Insights rows and Apple MDM's
    DeviceInformation has no CPU key, but for Apple Silicon Macs the marketing
    name carries the chip: "MacBook Air (15-inch, M4, 2025)" -> "Apple M4".
    Used only when no real CPU value exists; Intel Macs (no designator in the
    name, unknowable SKU) are never guessed.
    """
    match = _APPLE_SILICON_RE.search(model or "")
    if match is None:
        return None
    return "Apple " + " ".join(match.group(1).split())


def _is_agentless_mac(item: dict) -> bool:
    """A Mac managed via MDM only (no JumpCloud agent installed)."""
    text = f"{item.get('os') or ''} {item.get('osFamily') or ''}".lower()
    return any(hint in text for hint in _MAC_OS_HINTS) and not _clean(item.get("agentVersion"))


def _capacity_to_gb(value: object) -> float | None:
    """Apple MDM ``deviceCapacity`` is a float already in GB (not bytes)."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return round(number, 1)


def _infer_brand(item: dict, apple_mdm: bool) -> str | None:
    """Brand for devices the base payload leaves without a vendor.

    Apple platforms (or any Apple-MDM-enrolled device) -> "Apple"; Android ->
    the reported manufacturer if the payload carries one. Nothing is invented
    for other platforms.
    """
    text = f"{item.get('os') or ''} {item.get('osFamily') or ''}".lower()
    if apple_mdm or any(hint in text for hint in _APPLE_OS_HINTS):
        return "Apple"
    if "android" in text:
        return _clean(item.get("manufacturer")) or _clean(item.get("make"))
    return None


def _map_device(
    item: dict,
    info: dict | None = None,
    insight_disk_bytes: float | None = None,
    insight_macs: list[str] | None = None,
    mdm_device: dict | None = None,
    assigned_user_external_id: str | None = None,
) -> ExternalDevice:
    # /api/systems payloads vary by agent/OS; read hardware fields defensively.
    # Precedence for each field: System Insights (agent devices) -> base payload
    # -> Apple MDM enrichment (mobiles have only the last). Blank values fall
    # through so nothing is fabricated.
    info = info or {}
    insights = item.get("systemInsights") or {}
    mdm_device = mdm_device or {}
    mdm_info = mdm_device.get("deviceInformation") or {}
    memory = item.get("totalMemory") or item.get("memory") or insights.get("memory")
    storage = item.get("totalStorage") or insights.get("totalStorage") or insights.get("diskSize")
    model = prettify_apple_model(
        _clean(info.get("hardware_model"))
        or _clean(item.get("hardwareModel"))
        or _clean(item.get("model"))
        or _clean(item.get("modelName"))
        or _clean(insights.get("hardwareModel"))
        or _clean(insights.get("model"))
        # Apple MDM: prefer the friendly marketing name; modelName may itself be
        # an identifier, which prettify_apple_model still translates.
        or _clean(mdm_info.get("modelMarketingName"))
        or _clean(mdm_info.get("modelName"))
        or _clean(mdm_device.get("modelFamily"))
    )
    name = (
        item.get("displayName")
        or item.get("hostname")
        or item.get("serialNumber")
        or item["_id"]
    )
    macs = insight_macs or _mac_addresses(item)
    wifi_mac = _normalize_mac(mdm_info.get("wifiMac"))
    if wifi_mac and wifi_mac not in macs and len(macs) < MAX_MACS:
        macs = [*macs, wifi_mac]
    return ExternalDevice(
        external_id=item["_id"],
        serial_number=item.get("serialNumber") or None,
        name=name,
        hostname=item.get("hostname"),
        os=item.get("os"),
        os_version=item.get("version") or _clean(mdm_device.get("osVersion")),
        cpu=(
            _clean(info.get("cpu_brand"))
            or item.get("cpu")
            or item.get("processor")
            or insights.get("cpu")
            or insights.get("processor")
            # Agentless Macs have no CPU source anywhere in JumpCloud; infer
            # Apple Silicon chips from the marketing model name (never
            # overrides a real value — it is the last fallback).
            or _infer_apple_silicon_cpu(model)
        ),
        memory_gb=bytes_to_gb(info.get("physical_memory")) or bytes_to_gb(memory),
        storage_gb=(
            bytes_to_gb(insight_disk_bytes)
            or bytes_to_gb(storage)
            or _capacity_to_gb(mdm_info.get("deviceCapacity"))
        ),
        mac_addresses=macs,
        agent_version=item.get("agentVersion"),
        last_contact_at=parse_datetime(item.get("lastContact")),
        model=model,
        brand=(
            _clean(info.get("hardware_vendor"))
            or _clean(item.get("hwVendor"))
            or _clean(item.get("make"))
            or _clean(insights.get("hardwareVendor"))
            or _clean(insights.get("make"))
            or _infer_brand(item, apple_mdm=bool(mdm_device))
        ),
        category_hint=guess_category(item.get("os"), item.get("displayName"), model),
        assigned_user_external_id=assigned_user_external_id,
        raw=item,
    )


def _map_user(item: dict) -> ExternalUser | None:
    email = (item.get("email") or "").strip()
    if not email:
        return None  # people require an email; skip service-style accounts
    full_name = (
        item.get("displayname")
        or " ".join(part for part in (item.get("firstname"), item.get("lastname")) if part)
        or email
    )
    is_active = bool(item.get("activated", True)) and not item.get("suspended", False)
    return ExternalUser(
        external_id=item["_id"],
        full_name=full_name,
        email=email,
        department=item.get("department") or None,
        is_active=is_active,
    )


class JumpCloudConnector:
    provider = "jumpcloud"

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Tests inject an httpx.Client backed by httpx.MockTransport so no live
        # HTTP ever happens; production lazily opens a real client per fetch.
        self.client = client
        self.last_warnings: list[str] = []

    def pop_warnings(self) -> list[str]:
        """Return and clear non-fatal warnings from the last ``fetch_devices``."""
        warnings, self.last_warnings = self.last_warnings, []
        return warnings

    @contextmanager
    def _http(self) -> Iterator[httpx.Client]:
        if self.client is not None:
            yield self.client
        else:
            with httpx.Client(base_url=BASE_URL, timeout=TIMEOUT) as client:
                yield client

    @staticmethod
    def _headers(settings: dict) -> dict[str, str]:
        # v2 endpoints (Apple MDM in particular) reply 406 unless the Accept
        # header is explicitly application/json — httpx's default */* is refused.
        return {
            "x-api-key": settings.get("api_key", ""),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _paginate(self, settings: dict, path: str) -> Iterator[dict]:
        with self._http() as client:
            skip = 0
            while True:
                response = get_with_retry(
                    client,
                    path,
                    params={"limit": PAGE_SIZE, "skip": skip},
                    headers=self._headers(settings),
                )
                response.raise_for_status()
                payload = response.json()
                results = payload.get("results") or []
                yield from results
                skip += len(results)
                if not results or skip >= (payload.get("totalCount") or 0):
                    return

    def _paged_array(
        self,
        client: httpx.Client,
        settings: dict,
        path: str,
        denied_warning: Callable[[int], str],
        params: dict | None = None,
    ) -> list[dict]:
        """Page through a v2 list endpoint that returns a bare JSON array.

        There is no ``totalCount``; a page shorter than ``PAGE_SIZE`` ends the
        sweep. 429/5xx get bounded retries (``get_with_retry``); a 429 that
        survives them degrades to the partial rows collected so far with a
        rate-limit warning (NOT the "endpoint disabled" warning — the two mean
        very different things). 401/402/403/404 (endpoint disabled, unlicensed
        or forbidden) degrades to an empty list and queues ``denied_warning``
        for the sync run log (deduplicated).
        """
        rows: list[dict] = []
        skip = 0
        while True:
            response = get_with_retry(
                client,
                path,
                params={**(params or {}), "limit": PAGE_SIZE, "skip": skip},
                headers=self._headers(settings),
            )
            if response.status_code == 429:
                warning = (
                    f"{path} rate limited (HTTP 429) — enrichment truncated; "
                    "the next scheduled run will pick up the rest."
                )
                if warning not in self.last_warnings:
                    logger.warning("JumpCloud %s", warning)
                    self.last_warnings.append(warning)
                return rows
            # Enrichment endpoints must never fail the whole sync: any other 4xx
            # (denied, unlicensed, 406 content negotiation, ...) degrades to
            # base-payload data with a warning in the run log.
            if 400 <= response.status_code < 500:
                warning = denied_warning(response.status_code)
                if warning not in self.last_warnings:
                    logger.warning("JumpCloud %s: %s", path, warning)
                    self.last_warnings.append(warning)
                return []
            response.raise_for_status()
            page = response.json() or []
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                return rows
            skip += len(page)

    def _insight_rows(self, client: httpx.Client, settings: dict, path: str) -> list[dict]:
        """Page through a System Insights v2 list endpoint."""
        return self._paged_array(client, settings, path, _insights_denied_warning)

    def _fetch_apple_mdm(self, client: httpx.Client, settings: dict) -> dict[str, dict]:
        """Sweep Apple MDM enrollments into a serial/udid -> device map.

        ``GET /applemdms`` yields the enrollments; each enrollment's
        ``/devices`` lists its managed Apple devices. Keyed by both serial and
        udid so systems can join on whichever the base payload carries. Degrades
        to an empty map (with a warning) when MDM access is denied, and stays
        empty and silent for tenants with no Apple MDM configured (200 ``[]``).
        """
        by_key: dict[str, dict] = {}
        for enrollment in self._paged_array(
            client, settings, APPLE_MDMS_PATH, _apple_mdm_denied_warning
        ):
            mdm_id = enrollment.get("id")
            if not mdm_id:
                continue
            path = f"{APPLE_MDMS_PATH}/{mdm_id}/devices"
            for device in self._paged_array(client, settings, path, _apple_mdm_denied_warning):
                for key in (device.get("serialNumber"), device.get("udid")):
                    cleaned = _clean(key)
                    if cleaned:
                        by_key.setdefault(cleaned, device)
        return by_key

    def _fetch_insights(
        self, client: httpx.Client, settings: dict
    ) -> tuple[dict[str, dict], dict[str, float], dict[str, list[str]]]:
        """Sweep the four System Insights endpoints into per-system_id maps."""
        info: dict[str, dict] = {}
        for row in self._insight_rows(client, settings, SYSTEM_INFO_PATH):
            system_id = row.get("system_id")
            if system_id:
                info[system_id] = row

        disk_bytes: dict[str, float] = {}
        seen_disks: set[tuple[str, str]] = set()
        for row in self._insight_rows(client, settings, DISK_INFO_PATH):
            system_id = row.get("system_id")
            if not system_id:
                continue
            disk_id = row.get("id")
            if disk_id is not None:  # the API may repeat a disk across pages
                key = (system_id, str(disk_id))
                if key in seen_disks:
                    continue
                seen_disks.add(key)
            try:
                size = float(row.get("disk_size"))  # int or numeric string
            except (TypeError, ValueError):
                continue
            if size <= 0:
                continue
            disk_bytes[system_id] = disk_bytes.get(system_id, 0.0) + size

        # osquery's disk_info table is Windows-centric and returns no rows for
        # macOS, so Macs would sync with empty storage. APFS Macs do report
        # capacity through the mounts table: the "/" and "/System/Volumes/Data"
        # mounts both show the size of the shared APFS container, so max() over
        # a system's mounts is the container capacity — never sum mounts, the
        # volumes overlap. Used only as a fallback when disk_info has nothing.
        mount_bytes: dict[str, float] = {}
        for row in self._insight_rows(client, settings, MOUNTS_PATH):
            system_id = row.get("system_id")
            if not system_id:
                continue
            if str(row.get("type") or "").strip().lower() in _IGNORED_MOUNT_TYPES:
                continue
            try:
                size = float(row.get("blocks")) * float(row.get("blocks_size"))
            except (TypeError, ValueError):  # int or numeric string expected
                continue
            if size <= 0:
                continue
            mount_bytes[system_id] = max(mount_bytes.get(system_id, 0.0), size)
        for system_id, size in mount_bytes.items():
            if not disk_bytes.get(system_id):  # absent or zero -> mounts fallback
                disk_bytes[system_id] = size

        macs: dict[str, list[str]] = {}
        for row in self._insight_rows(client, settings, INTERFACE_DETAILS_PATH):
            system_id = row.get("system_id")
            mac = _normalize_mac(row.get("mac"))
            if not system_id or not mac:
                continue
            device_macs = macs.setdefault(system_id, [])
            if mac not in device_macs and len(device_macs) < MAX_MACS:
                device_macs.append(mac)
        return info, disk_bytes, macs

    def _fetch_bindings(self, settings: dict, systems: list[dict]) -> dict[str, str]:
        """Resolve each system's bound user (system_id -> user id), cheaply.

        Two sources, in precedence order:

        1. ``primarySystemUser.id`` straight from the ``/api/systems`` payload —
           JumpCloud's explicit device-owner designation (set automatically by
           Self-Service Account Provisioning / Automated Device Enrollment, or
           by admins; see https://jumpcloud.com/support/automate-device-primary-user-assignment-with-powershell).
           Zero extra HTTP calls.
        2. For systems without a primary user:
           ``GET /api/v2/systems/{system_id}/associations?targets=user``
           (https://docs.jumpcloud.com/api/2.0/index.html#operation/graph_systemAssociationsList)
           — the *direct* system<->user bindings, one call per remaining system
           (bare-array ``limit``/``skip`` pagination).

        Why this endpoint: JumpCloud has no bulk graph read, so some per-entity
        sweep is unavoidable. The system->user direction costs ~1 call per
        device (~200 here) vs ~1 per user (~2000) in the user->systems
        direction. The ``/systems/{id}/users`` traversal endpoint was rejected
        because it also returns *indirect* (group-derived) access, which makes
        every group-managed device look multi-user; and the Apple MDM device
        payload carries no user binding at all (``apple-mdm-device`` schema in
        https://docs.jumpcloud.com/api/2.0/index.yaml).

        A system with several directly-bound users is ambiguous and skipped
        with a queued run-log line. The first 4xx aborts the association sweep
        (every later call would be denied identically): devices still sync,
        a warning is queued, and only primary-user bindings survive.
        """
        bindings: dict[str, str] = {}
        remaining: list[dict] = []
        for item in systems:
            primary = (item.get("primarySystemUser") or {}).get("id")
            if primary:
                bindings[item["_id"]] = primary
            else:
                remaining.append(item)
        if not remaining:
            return bindings
        with self._http() as client:
            for item in remaining:
                warnings_before = len(self.last_warnings)
                rows = self._paged_array(
                    client,
                    settings,
                    f"/api/v2/systems/{item['_id']}/associations",
                    _bindings_denied_warning,
                    params={"targets": "user"},
                )
                if len(self.last_warnings) > warnings_before:
                    break  # denied — every remaining system would fail identically
                user_ids: list[str] = []
                for row in rows:
                    target = row.get("to") or {}
                    if (
                        target.get("type") == "user"
                        and target.get("id")
                        and target["id"] not in user_ids
                    ):
                        user_ids.append(target["id"])
                if len(user_ids) == 1:
                    bindings[item["_id"]] = user_ids[0]
                elif user_ids:
                    name = item.get("displayName") or item.get("hostname") or item["_id"]
                    self.last_warnings.append(
                        f"device {name} has {len(user_ids)} bound users upstream — "
                        "ambiguous, assignment not synced"
                    )
        return bindings

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        try:
            with self._http() as client:
                response = client.get(
                    "/api/systems", params={"limit": 1}, headers=self._headers(settings)
                )
                response.raise_for_status()
                total = response.json().get("totalCount", 0)
        except Exception as exc:  # noqa: BLE001 - report any failure as a message
            return False, f"JumpCloud connection failed: {exc}"
        return True, f"Connected to JumpCloud ({total} systems visible)."

    def fetch_devices(self, settings: dict) -> Iterator[ExternalDevice]:
        self.last_warnings = []
        with self._http() as client:
            info, disk_bytes, macs = self._fetch_insights(client, settings)
            mdm_devices = self._fetch_apple_mdm(client, settings)
        systems = list(self._paginate(settings, "/api/systems"))
        bindings = self._fetch_bindings(settings, systems)
        mdm_only_macs = 0
        for item in systems:
            system_id = item["_id"]
            if _is_agentless_mac(item):
                mdm_only_macs += 1
            serial = _clean(item.get("serialNumber"))
            udid = _clean(((item.get("mdm") or {}).get("internal") or {}).get("deviceId"))
            mdm_device = None
            for key in (serial, udid):
                if key and key in mdm_devices:
                    mdm_device = mdm_devices[key]
                    break
            yield _map_device(
                item,
                info=info.get(system_id),
                insight_disk_bytes=disk_bytes.get(system_id),
                insight_macs=macs.get(system_id),
                mdm_device=mdm_device,
                assigned_user_external_id=bindings.get(system_id),
            )
        if mdm_only_macs:
            # Informational, not an error: JumpCloud genuinely has no CPU/RAM
            # source for agentless Macs (see the module docstring). One deduped
            # line per run via the ordinary warning channel.
            self.last_warnings.append(
                f"{mdm_only_macs} device(s) are MDM-only (no JumpCloud agent) — "
                "CPU/memory unavailable; install the agent for full hardware data"
            )

    def fetch_users(self, settings: dict) -> Iterator[ExternalUser]:
        for item in self._paginate(settings, "/api/systemusers"):
            user = _map_user(item)
            if user is not None:
                yield user


CONNECTORS[JumpCloudConnector.provider] = JumpCloudConnector()
