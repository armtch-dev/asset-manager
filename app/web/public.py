"""Public, unauthenticated QR "found device" page.

Mounted alongside the login page in the public area (no session dependency).
A single asset tag maps to a mobile-first card that names the owner and lets a
finder file a one-tap stolen/found report. The only mutation an anonymous
visitor can trigger is the fixed ``stolen_report`` flag — no free text is
collected, no input is reflected, and there are no off-site redirects.
"""

from fastapi import APIRouter, Request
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
from app.services.webhooks import emit
from app.web import templates
from app.web.deps import DbSession

router = APIRouter()

STOLEN_FLAG = "stolen_report"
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
    if asset.company and asset.company.name:
        return asset.company.name
    org_name = (get_settings().org_name or "").strip()
    return org_name or "its registered owner"


def _render(request: Request, asset: Asset, *, state: str | None = None) -> Response:
    return templates.TemplateResponse(
        request,
        "public_asset.html",
        {"asset": asset, "owner": _owner_name(asset), "state": state},
    )


@router.get("/t/{asset_tag}")
def public_asset_page(request: Request, db: DbSession, asset_tag: str) -> Response:
    return _render(request, _lookup(db, asset_tag))


@router.post("/t/{asset_tag}/report")
def public_report(request: Request, db: DbSession, asset_tag: str) -> Response:
    asset = _lookup(db, asset_tag)
    if STOLEN_FLAG in (asset.custom_fields or {}):
        return _render(request, asset, state="already")  # idempotent: no second audit/webhook
    report = {"reported_at": utcnow().isoformat()}
    asset.custom_fields = {**(asset.custom_fields or {}), STOLEN_FLAG: report}
    db.flush()
    write_audit(
        db, _PUBLIC_ACTOR, "update", "asset", asset.id,
        build_diff({STOLEN_FLAG: None}, {STOLEN_FLAG: report}),
    )
    db.commit()
    snapshot = get_asset(db, asset.id)
    emit("asset.report_stolen", AssetRead.from_model(snapshot).model_dump(mode="json"))
    return _render(request, snapshot, state="reported")
