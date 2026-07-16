"""JumpCloud connector (REST API v1/v2, ``x-api-key`` auth).

Devices come from ``GET /api/systems`` and users from ``GET /api/systemusers``,
both paginated with ``limit``/``skip`` against the response ``totalCount``.

Hardware detail (CPU, memory, storage, MACs, vendor/model) is NOT in the base
``/api/systems`` payload — it is enriched from the System Insights v2 list
endpoints (``system_info``, ``disk_info``, ``interface_details``, ``mounts``),
which return bare JSON arrays paginated with ``limit``/``skip`` (no
``totalCount``; a short page ends the sweep). When System Insights is disabled
or forbidden the sweep degrades gracefully: devices still sync with base fields
and a warning is queued for the sync run log (see ``pop_warnings``).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from app.integrations.base import (
    CONNECTORS,
    ExternalDevice,
    ExternalUser,
    bytes_to_gb,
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

#: Pseudo-filesystems in the mounts table that never represent real storage.
_IGNORED_MOUNT_TYPES = ("devfs", "autofs")

#: Statuses meaning "System Insights not available for this tenant/key" rather
#: than a transient failure; the device sync proceeds with base fields only.
_INSIGHTS_DENIED_STATUSES = (401, 402, 403, 404)

_HEX_DIGITS = set("0123456789abcdef")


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


def _map_device(
    item: dict,
    info: dict | None = None,
    insight_disk_bytes: float | None = None,
    insight_macs: list[str] | None = None,
) -> ExternalDevice:
    # /api/systems payloads vary by agent/OS; read hardware fields defensively.
    # System Insights values (``info``/``insight_*``) win; blank insights fall
    # back to whatever the base payload carries.
    info = info or {}
    insights = item.get("systemInsights") or {}
    memory = item.get("totalMemory") or item.get("memory") or insights.get("memory")
    storage = item.get("totalStorage") or insights.get("totalStorage") or insights.get("diskSize")
    model = (
        _clean(info.get("hardware_model"))
        or item.get("hardwareModel")
        or insights.get("hardwareModel")
        or insights.get("model")
    )
    name = (
        item.get("displayName")
        or item.get("hostname")
        or item.get("serialNumber")
        or item["_id"]
    )
    return ExternalDevice(
        external_id=item["_id"],
        serial_number=item.get("serialNumber") or None,
        name=name,
        hostname=item.get("hostname"),
        os=item.get("os"),
        os_version=item.get("version"),
        cpu=(
            _clean(info.get("cpu_brand"))
            or item.get("cpu")
            or item.get("processor")
            or insights.get("cpu")
            or insights.get("processor")
        ),
        memory_gb=bytes_to_gb(info.get("physical_memory")) or bytes_to_gb(memory),
        storage_gb=bytes_to_gb(insight_disk_bytes) or bytes_to_gb(storage),
        mac_addresses=insight_macs or _mac_addresses(item),
        agent_version=item.get("agentVersion"),
        last_contact_at=parse_datetime(item.get("lastContact")),
        model=model,
        brand=(
            _clean(info.get("hardware_vendor"))
            or item.get("make")
            or insights.get("hardwareVendor")
            or insights.get("make")
        ),
        category_hint=guess_category(item.get("os"), item.get("displayName"), model),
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
        return {"x-api-key": settings.get("api_key", "")}

    def _paginate(self, settings: dict, path: str) -> Iterator[dict]:
        with self._http() as client:
            skip = 0
            while True:
                response = client.get(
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

    def _insight_rows(self, client: httpx.Client, settings: dict, path: str) -> list[dict]:
        """Page through a System Insights v2 list endpoint (bare JSON array).

        There is no ``totalCount``; a page shorter than ``PAGE_SIZE`` ends the
        sweep. 401/402/403/404 (Insights disabled or not licensed) degrades to
        an empty list and queues a warning for the sync run log.
        """
        rows: list[dict] = []
        skip = 0
        while True:
            response = client.get(
                path,
                params={"limit": PAGE_SIZE, "skip": skip},
                headers=self._headers(settings),
            )
            if response.status_code in _INSIGHTS_DENIED_STATUSES:
                warning = (
                    f"System Insights unavailable (HTTP {response.status_code}) — "
                    "CPU/memory/storage/MACs not synced. "
                    "Enable System Insights in JumpCloud."
                )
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
        for item in self._paginate(settings, "/api/systems"):
            system_id = item["_id"]
            yield _map_device(
                item,
                info=info.get(system_id),
                insight_disk_bytes=disk_bytes.get(system_id),
                insight_macs=macs.get(system_id),
            )

    def fetch_users(self, settings: dict) -> Iterator[ExternalUser]:
        for item in self._paginate(settings, "/api/systemusers"):
            user = _map_user(item)
            if user is not None:
                yield user


CONNECTORS[JumpCloudConnector.provider] = JumpCloudConnector()
