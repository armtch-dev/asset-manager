from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentActor, DbSession
from app.schemas.assets import AssetCondition, AssetStatus, Source
from app.services.export import assets_csv, licenses_csv

router = APIRouter()


@router.get("/export/assets.csv")
def export_assets(
    db: DbSession,
    actor: CurrentActor,
    q: str | None = None,
    status: AssetStatus | None = None,
    category_id: int | None = None,
    assigned_to: int | None = None,
    company_id: int | None = None,
    location_id: int | None = None,
    vendor_id: int | None = None,
    condition: AssetCondition | None = None,
    source: Source | None = None,
    brand: str | None = None,
) -> StreamingResponse:
    filters = {
        "q": q,
        "status": status,
        "category_id": category_id,
        "assigned_to": assigned_to,
        "company_id": company_id,
        "location_id": location_id,
        "vendor_id": vendor_id,
        "condition": condition,
        "source": source,
        "brand": brand,
    }
    return StreamingResponse(
        assets_csv(db, filters),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="assets.csv"'},
    )


@router.get("/export/licenses.csv")
def export_licenses(db: DbSession, actor: CurrentActor) -> StreamingResponse:
    return StreamingResponse(
        licenses_csv(db),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="licenses.csv"'},
    )
