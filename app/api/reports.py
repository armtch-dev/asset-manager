"""Lost/stolen device reports API — the admin Reports tab's parity endpoints.

Reports are filed anonymously from the public QR tag pages (``/t/{asset_tag}``),
so there is no create endpoint here: admins only read the history and dismiss
the open reports for an asset.
"""

from fastapi import APIRouter, Query

from app.api.deps import AdminActor, DbSession
from app.schemas.common import Page
from app.schemas.reports import StolenReportRead
from app.services import reports as service
from app.services.assets import get_asset

router = APIRouter()


@router.get("", response_model=Page[StolenReportRead])
def list_reports(
    db: DbSession,
    actor: AdminActor,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> Page[StolenReportRead]:
    """Every report ever filed, newest first (dismissed ones included)."""
    items, total = service.list_reports(db, page=page, per_page=per_page)
    return Page(
        items=[StolenReportRead.from_model(item) for item in items],
        page=page,
        per_page=per_page,
        total=total,
    )


@router.post("/assets/{asset_id}/dismiss", status_code=204)
def dismiss_reports(asset_id: int, db: DbSession, actor: AdminActor) -> None:
    """Close every open report for an asset and clear its banner flag."""
    get_asset(db, asset_id)  # 404s for an unknown asset
    service.dismiss_report_for_asset(db, asset_id, actor)
