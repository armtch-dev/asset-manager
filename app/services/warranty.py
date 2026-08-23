"""Warranty & release-date lookups (computers only).

Design rules (see PLAN.md §14B B5): ``lookup_asset_warranty`` is proposal-only —
it never writes; ``apply_warranty`` is the explicit user confirm that writes
only the fields present in the payload. Existing manual dates are never touched
without it. The LLM is never used for the lookup itself; it only extracts
dates from pasted text (B5.4 in ``app.services.ai``).
"""

from __future__ import annotations

import re
from datetime import date

from sqlalchemy.orm import Session

from app.errors import problem
from app.integrations.warranty_base import (
    WARRANTY_LOOKUPS,
    WarrantyResult,
    detect_brand,
    looks_like_serial,
    parse_us_date,
)
from app.schemas.warranty import WarrantyApply
from app.services.assets import get_asset
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor
from app.services.webhooks import emit

#: Raw-payload keys that already carry warranty/purchase dates from an MDM
#: connector (Intune hardware info etc.) — surfaced with zero network calls.
_SYNCED_PURCHASE_KEYS = ("purchaseDate", "purchase_date", "enrolledDateTime")
_SYNCED_WARRANTY_KEYS = (
    "warrantyExpirationDate",
    "warrantyExpiration",
    "warrantyEndDate",
    "warranty_end_date",
    "coverageEndDate",
    "coverage_end_date",
)

_MODEL_YEAR_RE = re.compile(r"\b(20\d{2})\b")


def _scan_raw_payload(asset) -> WarrantyResult:
    """Warranty fields already synced from the MDM connector live in
    ``computer_detail.raw`` — no new network calls needed."""
    result = WarrantyResult(source="synced_payload")
    detail = asset.computer_detail
    raw = (detail.raw or {}) if detail is not None else {}
    if not isinstance(raw, dict):
        return result
    for key in _SYNCED_PURCHASE_KEYS:
        parsed = parse_us_date(raw.get(key))
        if parsed is not None:
            result.purchase_date = parsed
            break
    for key in _SYNCED_WARRANTY_KEYS:
        parsed = parse_us_date(raw.get(key))
        if parsed is not None:
            result.warranty_expires = parsed
            break
    return result


def _release_year_from_model(model: str | None) -> int | None:
    """Marketing names often carry the release year ("MacBook Pro (16-inch, 2021)")."""
    if not model:
        return None
    match = _MODEL_YEAR_RE.search(model)
    return int(match.group(1)) if match else None


def _to_proposal(asset, results: list[WarrantyResult]) -> dict:
    proposal: dict = {
        "sources": [result.source for result in results],
        "purchase_date": None,
        "warranty_expires": None,
        "coverage_status": None,
        "release_year": None,
        "model_hint": None,
        "warnings": [],
    }
    # Precedence: connector results (vendor-authoritative) > synced payload >
    # serial decode / model-name year. Later writers win, so iterate lowest
    # precedence first.
    ordered = sorted(results, key=lambda result: result.source == "synced_payload")
    for result in ordered:
        if result.purchase_date is not None:
            proposal["purchase_date"] = result.purchase_date
        if result.warranty_expires is not None:
            proposal["warranty_expires"] = result.warranty_expires
        if result.coverage_status:
            proposal["coverage_status"] = result.coverage_status
        if result.release_year is not None:
            proposal["release_year"] = result.release_year
        if result.model_hint:
            proposal["model_hint"] = result.model_hint
        proposal["warnings"].extend(result.warnings)
    if proposal["release_year"] is None:
        proposal["release_year"] = _release_year_from_model(asset.model)
    if proposal["purchase_date"] is None and proposal["warranty_expires"] is None:
        proposal["warnings"].append(
            "No purchase or warranty dates were found for this serial. "
            "Use 'Paste details' to extract them from a vendor document."
        )
    return proposal


def lookup_asset_warranty(db: Session, asset_id: int) -> dict:
    """Build a warranty proposal for one asset. Reads only — never writes."""
    asset = get_asset(db, asset_id)
    if asset.category is None or not asset.category.is_computer:
        problem(422, "Warranty lookup is only available for computer-type assets.")
    serial = (asset.serial_number or "").strip()
    if not serial:
        problem(422, "This asset has no serial number to look up.")
    if not looks_like_serial(serial):
        problem(422, "The stored serial number does not look valid; check it first.")

    results: list[WarrantyResult] = []
    synced = _scan_raw_payload(asset)
    if synced.purchase_date is not None or synced.warranty_expires is not None:
        results.append(synced)
    provider = detect_brand(asset.brand, serial)
    if provider is not None:
        connector = WARRANTY_LOOKUPS[provider]
        results.append(connector.lookup(serial, {}))
    else:
        results.append(
            WarrantyResult(
                source="unknown_brand",
                warnings=[
                    (f"No warranty provider is known for brand {asset.brand!r}; "
                    "try 'Paste details' with the vendor's warranty page text.")
                ],
            )
        )
    return _to_proposal(asset, results)


def apply_warranty(db: Session, asset_id: int, payload: WarrantyApply, actor: Actor):
    """Write the confirmed fields onto the asset (explicit confirm only).

    ``purchase_date``/``warranty_expires`` map onto the existing asset columns;
    ``release_year`` lands in ``custom_fields.release_year``. Every applied
    field is audited and a webhook event fires.
    """
    asset = get_asset(db, asset_id)
    changes: dict = {}
    before: dict = {}
    if payload.purchase_date is not None:
        before["purchase_date"] = asset.purchase_date.isoformat() if asset.purchase_date else None
        asset.purchase_date = payload.purchase_date
        changes["purchase_date"] = payload.purchase_date.isoformat()
    if payload.warranty_expires is not None:
        before["warranty_expires"] = (
            asset.warranty_expires.isoformat() if asset.warranty_expires else None
        )
        asset.warranty_expires = payload.warranty_expires
        changes["warranty_expires"] = payload.warranty_expires.isoformat()
    if payload.release_year is not None:
        fields = dict(asset.custom_fields or {})
        before["custom_fields.release_year"] = fields.get("release_year")
        fields["release_year"] = payload.release_year
        asset.custom_fields = fields
        changes["custom_fields.release_year"] = payload.release_year
    if not changes:
        return asset
    write_audit(
        db,
        actor,
        "warranty_update",
        "asset",
        asset.id,
        build_diff(before, changes),
    )
    db.commit()
    emit(
        "asset.warranty_updated",
        {
            "asset_id": asset.id,
            "asset_tag": asset.asset_tag,
            **changes,
        },
    )
    return asset


def warranty_proposal_from_dates(
    *, purchase_date: date | None, warranty_expires: date | None,
    coverage_status: str | None = None, release_year: int | None = None,
    source: str = "llm_extract",
) -> dict:
    """Shape an LLM-extracted (or otherwise constructed) result like a proposal
    so callers (API, web tab) treat every source identically."""
    warnings = []
    if purchase_date is None and warranty_expires is None:
        warnings.append("No dates could be extracted from that text.")
    return {
        "sources": [source],
        "purchase_date": purchase_date.isoformat() if purchase_date else None,
        "warranty_expires": warranty_expires.isoformat() if warranty_expires else None,
        "coverage_status": coverage_status,
        "release_year": release_year,
        "model_hint": None,
        "warnings": warnings,
    }
