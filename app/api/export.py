from datetime import date

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentActor, DbSession
from app.schemas.assets import AssetAttention, AssetCondition, AssetStatus, Source
from app.schemas.licenses import BillingCycle
from app.schemas.people import ContractType
from app.services.export import (
    ASSET_TABLE_COLUMNS,
    PERSON_TABLE_COLUMNS,
    assets_csv,
    licenses_csv,
    people_csv,
    select_columns,
)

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
    attention: AssetAttention | None = None,
    columns: str | None = None,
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
        "attention": attention,
    }
    # Resolved here, not inside the generator: an invalid key has to fail before
    # the streaming response starts sending 200/text-csv headers.
    selected = select_columns(ASSET_TABLE_COLUMNS, columns)
    return StreamingResponse(
        assets_csv(db, filters, selected),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="assets.csv"'},
    )


@router.get("/export/people.csv")
def export_people(
    db: DbSession,
    actor: CurrentActor,
    q: str | None = None,
    contract_type: ContractType | None = None,
    department: str | None = None,
    is_active: bool | None = None,
    columns: str | None = None,
) -> StreamingResponse:
    filters = {
        "q": q,
        "contract_type": contract_type,
        "department": department,
        "is_active": is_active,
    }
    selected = select_columns(PERSON_TABLE_COLUMNS, columns)
    return StreamingResponse(
        people_csv(db, filters, selected),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="people.csv"'},
    )


@router.get("/export/licenses.csv")
def export_licenses(
    db: DbSession, actor: CurrentActor, q: str | None = None,
    billing_cycle: BillingCycle | None = None, company_id: int | None = None,
    renewing_before: date | None = None, renewals_due: bool = False,
) -> StreamingResponse:
    return StreamingResponse(
        licenses_csv(db, {"q": q, "billing_cycle": billing_cycle, "company_id": company_id,
                          "renewing_before": renewing_before, "renewals_due": renewals_due}),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="licenses.csv"'},
    )
