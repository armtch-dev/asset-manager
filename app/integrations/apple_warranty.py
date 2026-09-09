"""Apple warranty lookup: checkcoverage API attempt + anonymous fallbacks.

Apple now gates ``checkcoverage.apple.com`` behind bot detection/CAPTCHA, so
the direct coverage POST typically answers HTTP 403. The connector still tries
it first (and parses the documented JSON shape if it ever succeeds), then falls
back to what remains available anonymously:

- ``support-sp.apple.com/sp/product`` resolves the serial's config snippet to
  the model name (legacy 11/12-char serials only; randomized ones error).
- The offline serial decode (apple_serial.py) supplies ``release_year``.

Exact purchase/coverage dates therefore require the manual paste flow or GSX;
failures degrade to warnings, never errors.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

import httpx

from app.integrations.apple_serial import decode_apple_serial
from app.integrations.warranty_base import APPLE, WARRANTY_LOOKUPS, WarrantyResult, parse_us_date

COVERAGE_URL = "https://checkcoverage.apple.com/api/v1/facade/coverage"
MODEL_URL = "https://support-sp.apple.com/sp/product"
TIMEOUT = 20.0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
ACCEPT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": USER_AGENT,
}
MODEL_HEADERS = {"Accept": "application/xml, text/xml", "User-Agent": USER_AGENT}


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
                if response.status_code == 200:
                    _apply_coverage_payload(result, response.json())
                elif response.status_code == 403:
                    result.warnings.append(
                        f"Apple coverage lookup returned HTTP {response.status_code}: "
                        "Apple blocks anonymous API calls (CAPTCHA-gated), so purchase/"
                        "warranty dates need manual entry or a GSX integration."
                    )
                    if decoded is None:
                        result.warnings.append(
                            "Serial number is not decodable (randomized or foreign); "
                            "no manufacture date could be determined."
                        )
                else:
                    result.warnings.append(
                        f"Apple coverage lookup returned HTTP {response.status_code} "
                        "(purchase/warranty dates unavailable)."
                    )
                model = _model_name(client, serial)
            if model is not None:
                result.model_hint = result.model_hint or model
        except (httpx.HTTPError, ValueError, ET.ParseError) as exc:
            result.warnings.append(f"Apple coverage lookup failed: {exc}")
        return result

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        try:
            with self._http() as client:
                response = client.post(
                    COVERAGE_URL, json={"serial": "0"}, headers=ACCEPT_HEADERS
                )
            # The endpoint answers (even for bogus serials) when reachable.
            message = f"Apple coverage endpoint reachable (HTTP {response.status_code})."
            if response.status_code == 403:
                message += (
                    " Anonymous calls are CAPTCHA-blocked; coverage dates come "
                    "from manual entry, model names still resolve."
                )
            return True, message
        except httpx.HTTPError as exc:
            return False, f"Apple coverage endpoint unreachable: {exc}"


def _apply_coverage_payload(result: WarrantyResult, payload: object) -> None:
    """Fill dates/status/model from the coverage JSON (documented shape)."""
    if not isinstance(payload, dict):
        result.warnings.append("Apple coverage returned an unexpected payload.")
        return
    result.raw["coverage"] = payload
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


def _serial_snippet(serial: str) -> str | None:
    """Config-code substring Apple's model service understands."""
    length = len(serial)
    if length == 11:
        return serial[-3:]
    if length == 12:
        return serial[-4:]
    if 2 < length < 5:
        return serial
    return None


def _model_name(client: httpx.Client, serial: str) -> str | None:
    """Resolve the model description from Apple's public snippet service."""
    snippet = _serial_snippet(serial.strip())
    if snippet is None:
        return None
    try:
        response = client.get(
            MODEL_URL,
            params={"cc": snippet.upper(), "lang": "en_US"},
            headers=MODEL_HEADERS,
        )
        root = ET.fromstring(response.text)
    except (httpx.HTTPError, ValueError, ET.ParseError):
        return None
    name = root.findtext("configCode")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


WARRANTY_LOOKUPS[AppleWarrantyConnector.provider] = AppleWarrantyConnector()
