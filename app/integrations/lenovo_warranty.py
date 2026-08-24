"""Lenovo warranty lookup via public pcsupport.lenovo.com endpoints (no key).

Two-step flow: the ``mse/getproducts`` resolver maps a serial to its canonical
product path, then the product's warranty page carries an embedded entitlements
JSON blob (the legacy getproduct/getiBaseWarranty v4 XHR routes were retired).
"""

from __future__ import annotations

import json
import re
from datetime import date

import httpx

from app.integrations.warranty_base import LENOVO, WARRANTY_LOOKUPS, WarrantyResult, parse_us_date

PRODUCT_RESOLVER_URL = "https://pcsupport.lenovo.com/us/en/api/v4/mse/getproducts"
WARRANTY_PAGE_URL = "https://pcsupport.lenovo.com/us/en/products/{product_id}/warranty"
TIMEOUT = 20.0
#: pcsupport.lenovo.com sits behind Akamai bot detection; default client UAs get HTTP 403.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
JSON_HEADERS = {"Accept": "application/json", "User-Agent": USER_AGENT}
PAGE_HEADERS = {"Accept": "text/html", "User-Agent": USER_AGENT}
#: Warranty-page blob lists holding entitlement rows, merged for the final answer.
ENTITLEMENT_LISTS = (
    "BaseWarranties",
    "UpmaWarranties",
    "BaseUpmaWarranties",
    "ContractWarranties",
)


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
                resolved = client.get(
                    PRODUCT_RESOLVER_URL, params={"productId": serial}, headers=JSON_HEADERS,
                )
                if resolved.status_code != 200:
                    result.warnings.append(
                        f"Lenovo lookup returned HTTP {resolved.status_code}."
                    )
                    return result
                product_id = _serial_product_id(resolved.json(), serial)
                if product_id is None:
                    result.warnings.append("Lenovo did not recognize this serial number.")
                    return result
                page = client.get(
                    WARRANTY_PAGE_URL.format(product_id=product_id.lower()),
                    headers=PAGE_HEADERS,
                )
            if page.status_code != 200:
                result.warnings.append(
                    f"Lenovo warranty page returned HTTP {page.status_code}."
                )
                return result
            payload = _embedded_warranty_json(page.text)
            if payload is None:
                result.warnings.append(
                    "Lenovo warranty page carried no entitlement data."
                )
                return result
            result.raw["warranty"] = payload
            name = payload.get("ProductName")
            if isinstance(name, str) and name.strip():
                result.model_hint = name.strip()
            result.purchase_date = _earliest_start(payload)
            result.warranty_expires = _latest_end(payload)
            result.coverage_status = _coverage_status(payload)
            if result.warranty_expires is None:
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
                    PRODUCT_RESOLVER_URL, params={"productId": "0"}, headers=JSON_HEADERS,
                )
            return True, f"Lenovo support endpoint reachable (HTTP {response.status_code})."
        except httpx.HTTPError as exc:
            return False, f"Lenovo support endpoint unreachable: {exc}"


def _serial_product_id(entries: object, serial: str) -> str | None:
    """Pick the resolver entry for a serial query; falls back to the first hit."""
    if not isinstance(entries, list):
        return None
    dicts = [entry for entry in entries if isinstance(entry, dict)]
    if not dicts:
        return None
    wanted = serial.strip().lower()
    exact = [
        entry for entry in dicts
        if isinstance(entry.get("Serial"), str)
        and entry["Serial"].strip().lower() == wanted
    ]
    for entry in exact or dicts:
        product_id = entry.get("Id")
        if isinstance(product_id, str) and product_id.strip():
            return product_id.strip().strip("/")
    return None


def _embedded_warranty_json(html: str) -> dict | None:
    """Extract the entitlements JSON object embedded in the warranty page."""
    anchor = html.find("BaseWarranties")
    if anchor == -1:
        return None
    window_start = max(0, anchor - 8000)
    window = html[window_start:anchor]
    for match in reversed(list(re.finditer(r"\{", window))):
        start = window_start + match.start()
        blob = _balanced_object(html, start)
        if blob is None:
            continue
        try:
            payload = json.loads(blob)
        except ValueError:
            continue
        if isinstance(payload, dict) and "BaseWarranties" in payload:
            return payload
    return None


def _balanced_object(text: str, start: int) -> str | None:
    """Return the balanced-brace JSON object beginning at ``start``, if any."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _entitlements(payload: dict) -> list[dict]:
    rows: list[dict] = []
    for key in ENTITLEMENT_LISTS:
        value = payload.get(key)
        if isinstance(value, list):
            rows.extend(item for item in value if isinstance(item, dict))
    return rows


def _earliest_start(payload: dict) -> date | None:
    starts = [
        parsed for row in _entitlements(payload)
        if (parsed := parse_us_date(row.get("Start"))) is not None
    ]
    return min(starts) if starts else None


def _latest_end(payload: dict) -> date | None:
    ends = [
        parsed for row in _entitlements(payload)
        if (parsed := parse_us_date(row.get("End"))) is not None
    ]
    return max(ends) if ends else None


def _coverage_status(payload: dict) -> str | None:
    statuses = [
        str(row["StatusV2"]).strip().lower()
        for row in _entitlements(payload)
        if isinstance(row.get("StatusV2"), str) and row["StatusV2"].strip()
    ]
    if "active" in statuses:
        return "Active"
    if statuses:
        return "Expired"
    return None


WARRANTY_LOOKUPS[LenovoWarrantyConnector.provider] = LenovoWarrantyConnector()
