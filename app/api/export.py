from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentActor, DbSession
from app.services.export import assets_csv, licenses_csv

router = APIRouter()


@router.get("/export/assets.csv")
def export_assets(db: DbSession, actor: CurrentActor) -> StreamingResponse:
    return StreamingResponse(
        assets_csv(db),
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
