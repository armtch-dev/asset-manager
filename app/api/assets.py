from fastapi import APIRouter, Query, Response
from fastapi.responses import StreamingResponse

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.schemas.assets import (
    AssetAttention,
    AssetCondition,
    AssetCreate,
    AssetHistory,
    AssetRead,
    AssetStatus,
    AssetUpdate,
    AssignmentRead,
    AssignmentSyncRequest,
    AssignRequest,
    BulkAssignRequest,
    BulkAssignResult,
    BulkDeleteRequest,
    BulkDeleteResult,
    BulkUpdateRequest,
    BulkUpdateResult,
    SharedDeviceRequest,
    Source,
)
from app.schemas.common import AuditEntryRead, Page
from app.schemas.warranty import WarrantyApply, WarrantyProposal
from app.services import assets as service
from app.services import fleet
from app.services import warranty as warranty_service

router = APIRouter()


@router.get("", response_model=Page[AssetRead])
def list_assets(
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
    include_deleted: bool = False,
    sort: str = "-updated_at",
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> Page[AssetRead]:
    items, total = service.list_assets(
        db,
        q=q,
        status=status,
        category_id=category_id,
        assigned_to=assigned_to,
        company_id=company_id,
        location_id=location_id,
        vendor_id=vendor_id,
        condition=condition,
        source=source,
        brand=brand,
        attention=attention,
        include_deleted=include_deleted,
        sort=sort,
        page=page,
        per_page=per_page,
    )
    return Page(
        items=[AssetRead.from_model(a) for a in items], page=page, per_page=per_page, total=total
    )


@router.post("", response_model=AssetRead, status_code=201)
def create_asset(payload: AssetCreate, db: DbSession, actor: AdminActor) -> AssetRead:
    return AssetRead.from_model(service.create_asset(db, payload, actor))


@router.post("/bulk", response_model=BulkUpdateResult)
def bulk_update_assets(
    payload: BulkUpdateRequest, db: DbSession, actor: AdminActor
) -> BulkUpdateResult:
    return BulkUpdateResult(
        **service.bulk_update(
            db,
            payload.ids,
            actor,
            status=payload.status,
            category_id=payload.category_id,
            location_id=payload.location_id,
            company_id=payload.company_id,
            condition=payload.condition,
        )
    )


@router.post("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_assets(
    payload: BulkDeleteRequest, db: DbSession, actor: AdminActor
) -> BulkDeleteResult:
    return BulkDeleteResult(**service.bulk_soft_delete(db, payload.ids, actor))


@router.post("/bulk-assign", response_model=BulkAssignResult)
def bulk_assign_assets(
    payload: BulkAssignRequest, db: DbSession, actor: AdminActor
) -> BulkAssignResult:
    return BulkAssignResult(
        **service.bulk_assign(db, payload.ids, payload.person_id, actor)
    )


@router.get("/{asset_id}/fleet")
def fleet_observations(asset_id: int, db: DbSession, actor: CurrentActor, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    asset = service.get_asset(db, asset_id, include_deleted=False)
    return fleet.visible(asset, admin=actor.role == "admin")


@router.get("/{asset_id}/fleet.csv")
def fleet_export(asset_id: int, db: DbSession, actor: CurrentActor) -> StreamingResponse:
    asset = service.get_asset(db, asset_id, include_deleted=False)
    groups = fleet.visible(asset, admin=actor.role == "admin")
    return StreamingResponse(fleet.csv_rows(groups), media_type="text/csv", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'attachment; filename="device-{asset_id}-fleet.csv"',
    })


@router.get("/{asset_id}", response_model=AssetRead)
def get_asset(asset_id: int, db: DbSession, actor: CurrentActor) -> AssetRead:
    return AssetRead.from_model(service.get_asset(db, asset_id))


@router.patch("/{asset_id}", response_model=AssetRead)
def update_asset(
    asset_id: int, payload: AssetUpdate, db: DbSession, actor: AdminActor
) -> AssetRead:
    return AssetRead.from_model(service.update_asset(db, asset_id, payload, actor))


@router.delete("/{asset_id}", status_code=204)
def delete_asset(asset_id: int, db: DbSession, actor: AdminActor) -> None:
    service.soft_delete_asset(db, asset_id, actor)


@router.post("/{asset_id}/assign", response_model=AssetRead)
def assign_asset(
    asset_id: int, payload: AssignRequest, db: DbSession, actor: AdminActor
) -> AssetRead:
    return AssetRead.from_model(
        service.assign_asset(db, asset_id, payload.person_id, payload.note, actor)
    )


@router.post("/{asset_id}/reassign", response_model=AssetRead)
def reassign_asset(
    asset_id: int, payload: AssignRequest, db: DbSession, actor: AdminActor
) -> AssetRead:
    """Hand an assigned asset directly to a different person (return + assign in
    one transaction). 409s when the asset has no open assignment — use assign."""
    return AssetRead.from_model(
        service.reassign_asset(db, asset_id, payload.person_id, payload.note, actor)
    )


@router.post("/{asset_id}/return", response_model=AssetRead)
def return_asset(asset_id: int, db: DbSession, actor: AdminActor) -> AssetRead:
    return AssetRead.from_model(service.return_asset(db, asset_id, actor))


@router.post("/{asset_id}/shared", response_model=AssetRead)
def set_shared_device(
    asset_id: int, payload: SharedDeviceRequest, db: DbSession, actor: AdminActor
) -> AssetRead:
    return AssetRead.from_model(service.set_shared_device(db, asset_id, payload.shared, actor))


@router.post("/{asset_id}/assignment-sync", response_model=AssetRead)
def set_assignment_sync(
    asset_id: int, payload: AssignmentSyncRequest, db: DbSession, actor: AdminActor
) -> AssetRead:
    """Detach ({"ignored": true}) or re-attach this asset's assignment from the
    connector binding; mirrors the Detach/Re-attach control on the detail page."""
    return AssetRead.from_model(
        service.set_assignment_sync_ignored(db, asset_id, payload.ignored, actor)
    )


@router.post("/{asset_id}/warranty/lookup", response_model=WarrantyProposal)
def warranty_lookup(asset_id: int, db: DbSession, actor: CurrentActor) -> WarrantyProposal:
    """Vendor/serial warranty proposal for one asset. Reads only — apply it
    with the companion endpoint after the user confirms."""
    return WarrantyProposal.model_validate(warranty_service.lookup_asset_warranty(db, asset_id))


@router.post("/{asset_id}/warranty/apply", response_model=AssetRead)
def warranty_apply(
    asset_id: int, payload: WarrantyApply, db: DbSession, actor: AdminActor
) -> AssetRead:
    return AssetRead.from_model(
        warranty_service.apply_warranty(db, asset_id, payload, actor)
    )


@router.get("/{asset_id}/history", response_model=AssetHistory)
def asset_history(asset_id: int, db: DbSession, actor: CurrentActor) -> AssetHistory:
    assignments, audit = service.asset_history(db, asset_id)
    return AssetHistory(
        assignments=[AssignmentRead.from_model(a) for a in assignments],
        audit=[AuditEntryRead.model_validate(entry) for entry in audit],
    )
