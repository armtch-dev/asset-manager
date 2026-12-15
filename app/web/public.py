"""Public, unauthenticated QR "found device" page.

Mounted alongside the login page in the public area (no session dependency).
A single asset tag maps to a mobile-first card that names the owner and lets a
finder file a stolen/found report. The only mutation an anonymous
visitor can trigger is setting the fixed ``stolen_report`` flag; the finder
may optionally attach a name, email, and/or phone number so the owner can
reach them. Submitted values are sanitized (stripped, length-capped, empty
values dropped) and stored in ``asset.custom_fields.stolen_report`` (the banner
flag on the asset detail page) plus a ``stolen_report`` history row for the admin
Reports tab — they are never rendered back on this public page, and there are no
off-site redirects.
"""

from fastapi import APIRouter, Form, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.errors import problem
from app.models import Asset, utcnow
from app.schemas.assets import AssetRead
from app.services.assets import get_asset
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor
from app.services.reports import STOLEN_FLAG, create_report
from app.services.webhooks import emit
from app.web import templates
from app.web.deps import DbSession

router = APIRouter()

#: Audit actor for anonymous QR reports -> "public:qr-report" in the log.
_PUBLIC_ACTOR = Actor(kind="public", id=0, label="qr-report", role="viewer")


def _lookup(db: DbSession, asset_tag: str) -> Asset:
    asset = db.scalar(
        select(Asset)
        .where(Asset.asset_tag == asset_tag, Asset.deleted_at.is_(None))
        .options(selectinload(Asset.company))
    )
    if asset is None:
        problem(404, "No device is registered for this tag.")
    return asset


def _owner_name(asset: Asset) -> str:
    company = asset.company.name.strip() if asset.company else ""
    return company or (get_settings().org_name or "").strip()


def _render(request: Request, asset: Asset, *, state: str | None = None) -> Response:
    return templates.TemplateResponse(
        request,
        "public_asset.html",
        {"asset": asset, "owner": _owner_name(asset), "state": state},
    )


@router.get("/t/{asset_tag}")
def public_asset_page(request: Request, db: DbSession, asset_tag: str) -> Response:
    asset = _lookup(db, asset_tag)
    state = "already" if STOLEN_FLAG in (asset.custom_fields or {}) else None
    return _render(request, asset, state=state)


def _clean(value: str | None, max_len: int) -> str | None:
    """Strip whitespace and cap length; return ``None`` for empty input."""
    if value is None:
        return None
    value = value.strip()[:max_len]
    return value or None


@router.post("/t/{asset_tag}/report")
def public_report(
    request: Request,
    db: DbSession,
    asset_tag: str,
    reporter_name: str | None = Form(default=None),
    reporter_email: str | None = Form(default=None),
    reporter_phone: str | None = Form(default=None),
) -> Response:
    asset = _lookup(db, asset_tag)
    if STOLEN_FLAG in (asset.custom_fields or {}):
        # Idempotent: no second audit/webhook, and no second history row either.
        return _render(request, asset, state="already")
    reported_at = utcnow()
    report = {"reported_at": reported_at.isoformat()}
    name = _clean(reporter_name, 200)
    email = _clean(reporter_email, 200)
    phone = _clean(reporter_phone, 50)
    if name:
        report["reporter_name"] = name
    if email:
        report["reporter_email"] = email
    if phone:
        report["reporter_phone"] = phone
    asset.custom_fields = {**(asset.custom_fields or {}), STOLEN_FLAG: report}
    # The durable history row and the banner flag are written in one transaction.
    create_report(db, asset, reported_at=reported_at, name=name, email=email, phone=phone)
    db.flush()
    write_audit(
        db, _PUBLIC_ACTOR, "update", "asset", asset.id,
        build_diff({STOLEN_FLAG: None}, {STOLEN_FLAG: report}),
    )
    db.commit()
    snapshot = get_asset(db, asset.id)
    emit("asset.report_stolen", AssetRead.from_model(snapshot).model_dump(mode="json"))
    return _render(request, snapshot, state="reported")
