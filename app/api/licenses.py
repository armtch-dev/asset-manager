from datetime import date

from fastapi import APIRouter, Query

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.schemas.common import Page
from app.schemas.licenses import BillingCycle, LicenseCreate, LicenseRead, LicenseUpdate
from app.services import licenses as service

router = APIRouter()


@router.get("", response_model=Page[LicenseRead])
def list_licenses(
    db: DbSession,
    actor: CurrentActor,
    q: str | None = None,
    billing_cycle: BillingCycle | None = None,
    company_id: int | None = None,
    renewing_before: date | None = None,
    include_deleted: bool = False,
    renewals_due: bool = False,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> Page[LicenseRead]:
    items, total = service.list_licenses(
        db,
        q=q,
        billing_cycle=billing_cycle,
        company_id=company_id,
        renewing_before=renewing_before,
        include_deleted=include_deleted,
        renewals_due=renewals_due,
        page=page,
        per_page=per_page,
    )
    return Page(
        items=[LicenseRead.from_model(li) for li in items],
        page=page,
        per_page=per_page,
        total=total,
    )


@router.post("", response_model=LicenseRead, status_code=201)
def create_license(payload: LicenseCreate, db: DbSession, actor: AdminActor) -> LicenseRead:
    return LicenseRead.from_model(service.create_license(db, payload, actor))


@router.get("/{license_id}", response_model=LicenseRead)
def get_license(license_id: int, db: DbSession, actor: CurrentActor) -> LicenseRead:
    return LicenseRead.from_model(service.get_license(db, license_id))


@router.patch("/{license_id}", response_model=LicenseRead)
def update_license(
    license_id: int, payload: LicenseUpdate, db: DbSession, actor: AdminActor
) -> LicenseRead:
    return LicenseRead.from_model(service.update_license(db, license_id, payload, actor))


@router.delete("/{license_id}", status_code=204)
def delete_license(license_id: int, db: DbSession, actor: AdminActor) -> None:
    service.soft_delete_license(db, license_id, actor)
