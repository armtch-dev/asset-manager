"""On-demand warranty/release-date lookups — a lighter protocol than the sync
``Connector``: one serial in, one structured ``WarrantyResult`` out.

Brand detection picks the connector: the asset's brand first, then serial-format
heuristics (Apple's 11/12-char factory serials are the most distinctive).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

from app.integrations.apple_serial import decode_apple_serial

#: Brand keys the warranty connectors register under.
APPLE = "apple"
DELL = "dell"
LENOVO = "lenovo"
HP = "hp"


@dataclass
class WarrantyResult:
    """Normalized outcome of one serial lookup.

    Every field is optional: a connector reports only what it could determine,
    and the service merges multiple sources (vendor API + serial decode + raw
    payload scan) with explicit precedence.
    """

    source: str
    purchase_date: date | None = None
    warranty_expires: date | None = None
    coverage_status: str | None = None
    release_year: int | None = None
    model_hint: str | None = None
    warnings: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


class WarrantyLookup(Protocol):
    """A vendor warranty provider. ``lookup`` never raises: failures come back
    as a result carrying only ``warnings`` (plus whatever partial data exists)."""

    provider: str

    def lookup(self, serial: str, settings: dict) -> WarrantyResult: ...

    def test_connection(self, settings: dict) -> tuple[bool, str]: ...


#: Registry populated by the provider modules on import (see __init__).
WARRANTY_LOOKUPS: dict[str, WarrantyLookup] = {}


_APPLE_YEAR_PREFIX = "apple"


def looks_like_serial(value: str | None) -> bool:
    """A loose sanity gate before any external call: alphanumerics only."""
    return bool(value) and re.fullmatch(r"[A-Za-z0-9\-]{5,32}", value.strip()) is not None


def detect_brand(brand: str | None, serial: str | None) -> str | None:
    """Pick a warranty provider from the asset's brand and serial shape."""
    brand_lower = (brand or "").strip().lower()
    if "apple" in brand_lower or "macbook" in brand_lower or "imac" in brand_lower:
        return APPLE
    if "dell" in brand_lower:
        return DELL
    if "lenovo" in brand_lower or "thinkpad" in brand_lower:
        return LENOVO
    if "hewlett" in brand_lower or "hp" in brand_lower.split():
        return HP
    if serial:
        cleaned = serial.strip().upper()
        if decode_apple_serial(cleaned) is not None:
            return APPLE
        if re.fullmatch(r"[A-Z0-9]{7}", cleaned):
            return DELL  # 7-char service tag
    return None


def parse_us_date(value: object) -> date | None:
    """Parse MM/DD/YYYY (Apple's coverage API), ISO YYYY-MM-DD, or an ISO
    datetime (MDM payloads); None otherwise."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if "/" in text:  # the MM/DD/YYYY shapes (Apple coverage endpoints)
        parts = text.split("/")
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            month, day, year = (int(part) for part in parts)
            try:
                return date(year, month, day)
            except ValueError:
                return None
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None
