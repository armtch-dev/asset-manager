"""Microsoft Intune connector (Microsoft Graph, MSAL client-credentials flow).

Devices come from ``GET /v1.0/deviceManagement/managedDevices`` and users from
``GET /v1.0/users``; both follow ``@odata.nextLink`` pagination. Settings:
``tenant_id``, ``client_id``, ``client_secret``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx
import msal

from app.integrations.base import (
    CONNECTORS,
    ExternalDevice,
    ExternalUser,
    bytes_to_gb,
    get_with_retry,
    guess_category,
    parse_datetime,
)

GRAPH_BASE = "https://graph.microsoft.com"
AUTHORITY = "https://login.microsoftonline.com/{tenant_id}"
SCOPES = ["https://graph.microsoft.com/.default"]
USERS_SELECT = "id,displayName,mail,department,accountEnabled"
TIMEOUT = 30.0

#: MSAL application instances keyed by (tenant_id, client_id, client_secret).
#: ``ConfidentialClientApplication`` holds the in-memory token cache, so
#: building a fresh app per call discarded it and forced a full OAuth token
#: round trip on every paginated endpoint (2+ per sync). Reusing one app per
#: settings tuple lets MSAL silently refresh an unexpired token.
_msal_apps: dict[tuple[str, str, str], msal.ConfidentialClientApplication] = {}


def acquire_token(settings: dict) -> str:
    """Get an app-only Graph token via MSAL client-credentials (cached app)."""
    key = (
        settings.get("client_id", ""),
        settings.get("tenant_id", ""),
        settings.get("client_secret", ""),
    )
    app = _msal_apps.get(key)
    if app is None:
        app = msal.ConfidentialClientApplication(
            settings.get("client_id", ""),
            authority=AUTHORITY.format(tenant_id=settings.get("tenant_id", "")),
            client_credential=settings.get("client_secret", ""),
        )
        _msal_apps[key] = app
    result = app.acquire_token_for_client(scopes=SCOPES)
    if "access_token" not in result:
        raise RuntimeError(
            result.get("error_description") or "Microsoft Graph token acquisition failed."
        )
    return result["access_token"]


def _map_device(item: dict) -> ExternalDevice:
    device_name = item.get("deviceName")
    macs: list[str] = []
    for mac in (item.get("wiFiMacAddress"), item.get("ethernetMacAddress")):
        if mac and mac not in macs:
            macs.append(mac)
    model = item.get("model")
    return ExternalDevice(
        external_id=item["id"],
        serial_number=item.get("serialNumber") or None,
        name=device_name or item.get("serialNumber") or item["id"],
        hostname=device_name,
        os=item.get("operatingSystem"),
        os_version=item.get("osVersion"),
        memory_gb=bytes_to_gb(item.get("physicalMemoryInBytes")),
        storage_gb=bytes_to_gb(item.get("totalStorageSpaceInBytes")),
        mac_addresses=macs,
        last_contact_at=parse_datetime(item.get("lastSyncDateTime")),
        model=model,
        brand=item.get("manufacturer"),
        category_hint=guess_category(item.get("operatingSystem"), device_name, model),
        # TODO: populate from managedDevice ``userId`` (the enrolled Azure AD
        # user) once assignment sync is wanted for Intune; None keeps the
        # sync engine's assignment step inert for this provider.
        assigned_user_external_id=None,
        raw=item,
    )


def _map_user(item: dict) -> ExternalUser | None:
    email = (item.get("mail") or "").strip()
    if not email:
        return None  # skip mail-less objects (rooms, service accounts)
    return ExternalUser(
        external_id=item["id"],
        full_name=item.get("displayName") or email,
        email=email,
        department=item.get("department") or None,
        is_active=bool(item.get("accountEnabled", True)),
    )


class IntuneConnector:
    provider = "intune"

    def __init__(
        self,
        client: httpx.Client | None = None,
        token_provider: Callable[[dict], str] | None = None,
    ) -> None:
        # Tests inject an httpx.Client (httpx.MockTransport) and a fake token
        # provider so neither Graph nor the MSAL token endpoint is ever hit.
        self.client = client
        self.token_provider = token_provider or acquire_token

    @contextmanager
    def _http(self) -> Iterator[httpx.Client]:
        if self.client is not None:
            yield self.client
        else:
            with httpx.Client(timeout=TIMEOUT) as client:
                yield client

    def _paginate(self, settings: dict, url: str) -> Iterator[dict]:
        headers = {"Authorization": f"Bearer {self.token_provider(settings)}"}
        with self._http() as client:
            next_url: str | None = url
            while next_url:
                response = get_with_retry(client, next_url, headers=headers)
                response.raise_for_status()
                payload = response.json()
                yield from payload.get("value") or []
                next_url = payload.get("@odata.nextLink")

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        try:
            token = self.token_provider(settings)
            with self._http() as client:
                response = client.get(
                    f"{GRAPH_BASE}/v1.0/deviceManagement/managedDevices",
                    params={"$top": 1},
                    headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - report any failure as a message
            return False, f"Microsoft Graph connection failed: {exc}"
        return True, "Connected to Microsoft Graph (managed devices readable)."

    def fetch_devices(self, settings: dict) -> Iterator[ExternalDevice]:
        url = f"{GRAPH_BASE}/v1.0/deviceManagement/managedDevices"
        for item in self._paginate(settings, url):
            yield _map_device(item)

    def fetch_users(self, settings: dict) -> Iterator[ExternalUser]:
        url = f"{GRAPH_BASE}/v1.0/users?$select={USERS_SELECT}"
        for item in self._paginate(settings, url):
            user = _map_user(item)
            if user is not None:
                yield user


CONNECTORS[IntuneConnector.provider] = IntuneConnector()
