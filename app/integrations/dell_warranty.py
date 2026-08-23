"""Dell warranty lookup via the TechDirect API.

OAuth client-credentials flow (``DELL_API_CLIENT_ID`` / ``DELL_API_CLIENT_SECRET``
env pair — both or neither). Without credentials the connector degrades to a
warning on every lookup instead of raising: a mixed fleet must still be able to
look up the vendors it has access for.
"""

from __future__ import annotations

import httpx

from app.config import get_settings
from app.integrations.warranty_base import DELL, WARRANTY_LOOKUPS, WarrantyResult, parse_us_date

TOKEN_URL = "https://api.dell.com/auth/oauth/v2/token"
#: Warranty endpoint for one service tag (TechDirect API v2).
WARRANTY_URL = "https://apigtwb2c.us.dell.com/PROD/sbil/eapi/v5/asset-entitlements"
TIMEOUT = 20.0


def _credentials() -> dict | None:
    settings = get_settings()
    if not settings.dell_api_client_id or not settings.dell_api_client_secret:
        return None
    return {
        "client_id": settings.dell_api_client_id,
        "client_secret": settings.dell_api_client_secret,
    }


class DellWarrantyConnector:
    provider = DELL

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Tests inject an httpx.Client backed by httpx.MockTransport.
        self.client = client

    def _http(self) -> httpx.Client:
        if self.client is not None:
            return self.client
        return httpx.Client(timeout=TIMEOUT)

    def _token(self) -> str:
        credentials = _credentials()
        if credentials is None:
            raise RuntimeError(
                "Dell TechDirect credentials are not configured "
                "(DELL_API_CLIENT_ID/DELL_API_CLIENT_SECRET)."
            )
        with self._http() as client:
            response = client.post(
                TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": credentials["client_id"],
                    "client_secret": credentials["client_secret"],
                },
            )
        response.raise_for_status()
        token = response.json().get("access_token")
        if not token:
            raise RuntimeError("Dell token endpoint returned no access_token.")
        return token

    def lookup(self, serial: str, settings: dict) -> WarrantyResult:
        result = WarrantyResult(source="dell_techdirect")
        try:
            token = self._token()
            with self._http() as client:
                response = client.get(
                    WARRANTY_URL,
                    params={"servicetags": serial},
                    headers={"Authorization": f"Bearer {token}"},
                )
            if response.status_code != 200:
                result.warnings.append(
                    f"Dell warranty lookup returned HTTP {response.status_code}."
                )
                return result
            payload = response.json()
            result.raw["entitlements"] = payload
            # The entitlements payload nests per-service-tag lists; scan it
            # defensively for the latest end date.
            end_date = _latest_end_date(payload)
            if end_date is not None:
                result.warranty_expires = end_date
            else:
                result.warnings.append(
                    "Dell returned no warranty end date for this service tag."
                )
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            result.warnings.append(f"Dell warranty lookup failed: {exc}")
        return result

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        try:
            self._token()
        except (httpx.HTTPError, RuntimeError) as exc:
            return False, f"Dell TechDirect connection failed: {exc}"
        return True, "Dell TechDirect token acquired."


def _latest_end_date(payload: object) -> object:
    """Walk a Dell entitlements payload for the newest end date string."""

    def walk(node: object) -> list[object]:
        if isinstance(node, dict):
            found: list[object] = []
            for key, value in node.items():
                if "enddate" in str(key).lower() and isinstance(value, str):
                    found.append(value)
                found.extend(walk(value))
            return found
        if isinstance(node, list):
            out: list[object] = []
            for item in node:
                out.extend(walk(item))
            return out
        return []

    dates = [parse_us_date(value) for value in walk(payload)]
    dates = [value for value in dates if value is not None]
    return max(dates) if dates else None


WARRANTY_LOOKUPS[DellWarrantyConnector.provider] = DellWarrantyConnector()
