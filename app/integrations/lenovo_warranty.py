"""Lenovo warranty lookup via the public pcsupport.lenovo.com API (no key)."""

from __future__ import annotations

import httpx

from app.integrations.warranty_base import LENOVO, WARRANTY_LOOKUPS, WarrantyResult, parse_us_date

PRODUCT_URL = "https://pcsupport.lenovo.com/us/en/api/v4/mse/getproduct"
WARRANTY_URL = "https://pcsupport.lenovo.com/us/en/api/v4/upsell/redport/getiBaseWarranty"
TIMEOUT = 20.0


class LenovoWarrantyConnector:
    provider = LENOVO

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Tests inject an httpx.Client backed by httpx.MockTransport.
        self.client = client

    def _http(self) -> httpx.Client:
        if self.client is not None:
            return self.client
        return httpx.Client(timeout=TIMEOUT)

    def lookup(self, serial: str, settings: dict) -> WarrantyResult:
        result = WarrantyResult(source="lenovo_support")
        try:
            with self._http() as client:
                product = client.get(
                    PRODUCT_URL, params={"serialNumber": serial},
                    headers={"Accept": "application/json"},
                )
                if product.status_code != 200:
                    result.warnings.append(
                        f"Lenovo lookup returned HTTP {product.status_code}."
                    )
                    return result
                product_payload = product.json()
                result.raw["product"] = product_payload
                product_id = _first_str(product_payload, "id")
                if product_id is None:
                    result.warnings.append("Lenovo did not recognize this serial number.")
                    return result
                warranty = client.get(
                    WARRANTY_URL, params={"productId": product_id},
                    headers={"Accept": "application/json"},
                )
            result.raw["warranty"] = warranty.json() if warranty.status_code == 200 else {}
            if warranty.status_code != 200:
                result.warnings.append(
                    f"Lenovo warranty lookup returned HTTP {warranty.status_code}."
                )
                return result
            payload = warranty.json()
            end_date = _first_date(payload)
            if end_date is not None:
                result.warranty_expires = end_date
            else:
                result.warnings.append(
                    "Lenovo returned no warranty end date for this serial."
                )
        except (httpx.HTTPError, ValueError) as exc:
            result.warnings.append(f"Lenovo warranty lookup failed: {exc}")
        return result

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        try:
            with self._http() as client:
                response = client.get(
                    PRODUCT_URL, params={"serialNumber": "0"},
                    headers={"Accept": "application/json"},
                )
            return True, f"Lenovo support endpoint reachable (HTTP {response.status_code})."
        except httpx.HTTPError as exc:
            return False, f"Lenovo support endpoint unreachable: {exc}"


def _first_str(payload: object, key: str) -> str | None:
    if isinstance(payload, dict):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _first_date(payload: object) -> object:
    """Deep-scan the warranty payload for the first parseable end date."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if "enddate" in key.lower() or "end" in key.lower():
                parsed = parse_us_date(value)
                if parsed is not None:
                    return parsed
            parsed = _first_date(value)
            if parsed is not None:
                return parsed
    elif isinstance(payload, list):
        for item in payload:
            parsed = _first_date(item)
            if parsed is not None:
                return parsed
    return None


WARRANTY_LOOKUPS[LenovoWarrantyConnector.provider] = LenovoWarrantyConnector()
