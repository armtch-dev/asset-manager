"""JumpCloud connector (REST API v1, ``x-api-key`` auth).

Devices come from ``GET /api/systems`` and users from ``GET /api/systemusers``,
both paginated with ``limit``/``skip`` against the response ``totalCount``.
"""

from __future__ import annotations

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

BASE_URL = "https://console.jumpcloud.com"
PAGE_SIZE = 100
TIMEOUT = 30.0


def _mac_addresses(item: dict) -> list[str]:
    macs: list[str] = []
    for iface in item.get("networkInterfaces") or []:
        address = iface.get("address") or ""
        family = (iface.get("family") or "").lower()
        if (family == "mac" or looks_like_mac(address)) and address and address not in macs:
            macs.append(address)
    return macs


def _map_device(item: dict) -> ExternalDevice:
    # /api/systems payloads vary by agent/OS; read hardware fields defensively.
    insights = item.get("systemInsights") or {}
    memory = item.get("totalMemory") or item.get("memory") or insights.get("memory")
    storage = item.get("totalStorage") or insights.get("totalStorage") or insights.get("diskSize")
    model = item.get("hardwareModel") or insights.get("hardwareModel") or insights.get("model")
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
            item.get("cpu")
            or item.get("processor")
            or insights.get("cpu")
            or insights.get("processor")
        ),
        memory_gb=bytes_to_gb(memory),
        storage_gb=bytes_to_gb(storage),
        mac_addresses=_mac_addresses(item),
        agent_version=item.get("agentVersion"),
        last_contact_at=parse_datetime(item.get("lastContact")),
        model=model,
        brand=item.get("make") or insights.get("hardwareVendor") or insights.get("make"),
        category_hint=guess_category(item.get("displayName"), model),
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
        for item in self._paginate(settings, "/api/systems"):
            yield _map_device(item)

    def fetch_users(self, settings: dict) -> Iterator[ExternalUser]:
        for item in self._paginate(settings, "/api/systemusers"):
            user = _map_user(item)
            if user is not None:
                yield user


CONNECTORS[JumpCloudConnector.provider] = JumpCloudConnector()
