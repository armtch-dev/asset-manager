from fastapi import APIRouter, Query

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.schemas.common import Page
from app.schemas.people import ContractType, PersonCreate, PersonRead, PersonUpdate
from app.services import people as service
from app.services.recovery import RecoveryHolder, list_recovery

router = APIRouter()


@router.get("", response_model=Page[PersonRead])
def list_people(
    db: DbSession,
    actor: CurrentActor,
    q: str | None = None,
    contract_type: ContractType | None = None,
    department: str | None = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> Page[PersonRead]:
    items, total = service.list_people(
        db, q=q, contract_type=contract_type, department=department, page=page, per_page=per_page
    )
    return Page(
        items=[PersonRead.from_model(p) for p in items], page=page, per_page=per_page, total=total
    )


@router.post("", response_model=PersonRead, status_code=201)
def create_person(payload: PersonCreate, db: DbSession, actor: AdminActor) -> PersonRead:
    return PersonRead.from_model(service.create_person(db, payload, actor))


@router.get("/recovery", response_model=Page[RecoveryHolder])
def equipment_recovery(
    db: DbSession,
    actor: AdminActor,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> Page[RecoveryHolder]:
    """Inactive people with outstanding equipment, paged by person."""
    items, total = list_recovery(db, page=page, per_page=per_page)
    return Page(items=items, page=page, per_page=per_page, total=total)

@router.get("/{person_id}", response_model=PersonRead)
def get_person(person_id: int, db: DbSession, actor: CurrentActor) -> PersonRead:
    return PersonRead.from_model(service.get_person(db, person_id))


@router.patch("/{person_id}", response_model=PersonRead)
def update_person(
    person_id: int, payload: PersonUpdate, db: DbSession, actor: AdminActor
) -> PersonRead:
    return PersonRead.from_model(service.update_person(db, person_id, payload, actor))


@router.delete("/{person_id}")
def delete_person(person_id: int, db: DbSession, actor: AdminActor) -> dict:
    deactivated = service.delete_person(db, person_id, actor)
    return {"deleted": not deactivated, "deactivated": deactivated}
