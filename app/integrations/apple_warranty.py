"""Apple warranty lookup: the public checkcoverage.apple.com endpoint.

No API key. The endpoint returns the device's purchase date and coverage end
date as JSON; it is unofficial (not a documented Apple API), so the parser is
defensive: dates are read flexibly, the payload is kept in ``raw``, and any
failure degrades to a warning instead of an error.

Combined with the offline serial decode (apple_serial.py): the coverage dates
are authoritative, while ``release_year`` comes from the decoded manufacture
year when the endpoint has nothing better.
"""

from __future__ import annotations

import httpx

from app.integrations.apple_serial import decode_apple_serial
from app.integrations.warranty_base import APPLE, WARRANTY_LOOKUPS, WarrantyResult, parse_us_date

COVERAGE_URL = "https://checkcoverage.apple.com/api/v1/facade/coverage"
TIMEOUT = 20.0
ACCEPT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/javascript",
    "User-Agent": "Mozilla/5.0 (AssetManager)",
}


class AppleWarrantyConnector:
    provider = APPLE

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Tests inject an httpx.Client backed by httpx.MockTransport.
        self.client = client

    def _http(self) -> httpx.Client:
        if self.client is not None:
            return self.client
        return httpx.Client(timeout=TIMEOUT)

    def lookup(self, serial: str, settings: dict) -> WarrantyResult:
        result = WarrantyResult(source="apple_coverage")
        decoded = decode_apple_serial(serial)
        if decoded is not None:
            result.release_year = decoded["manufacture_year"]
            result.raw["serial_decode"] = decoded
        try:
            with self._http() as client:
                response = client.post(COVERAGE_URL, json={"serial": serial}, headers=ACCEPT_HEADERS)
            if response.status_code != 200:
                result.warnings.append(
                    f"Apple coverage lookup returned HTTP {response.status_code} "
                    "(purchase/warranty dates unavailable)."
                )
                if decoded is None:
                    result.warnings.append(
                        "Serial number is not decodable (randomized or foreign); "
                        "no manufacture date could be determined."
                    )
                return result
            payload = response.json()
            result.raw["coverage"] = payload
            if not isinstance(payload, dict):
                result.warnings.append("Apple coverage returned an unexpected payload.")
                return result
            result.purchase_date = parse_us_date(
                payload.get("purchaseDate") or payload.get("purchase_date")
            )
            result.warranty_expires = parse_us_date(
                payload.get("coverageEndDate") or payload.get("coverage_end_date")
            )
            status = payload.get("warrantyStatus") or payload.get("coverageStatus")
            if isinstance(status, str) and status.strip():
                result.coverage_status = status.strip()
            model = payload.get("configDescription") or payload.get("productName")
            if isinstance(model, str) and model.strip():
                result.model_hint = model.strip()
            if result.purchase_date is None and result.warranty_expires is None:
                result.warnings.append(
                    "Apple coverage returned no purchase or coverage dates "
                    "(device may be out of coverage)."
                )
        except httpx.HTTPError as exc:
            result.warnings.append(f"Apple coverage lookup failed: {exc}")
        return result

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        try:
            with self._http() as client:
                response = client.post(
                    COVERAGE_URL, json={"serial": "0"}, headers=ACCEPT_HEADERS
                )
            # The endpoint answers (even for bogus serials) when reachable.
            return True, f"Apple coverage endpoint reachable (HTTP {response.status_code})."
        except httpx.HTTPError as exc:
            return False, f"Apple coverage endpoint unreachable: {exc}"


WARRANTY_LOOKUPS[AppleWarrantyConnector.provider] = AppleWarrantyConnector()
