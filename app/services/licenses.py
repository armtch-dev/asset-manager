from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.models import License, Vendor, utcnow
from app.schemas.licenses import LicenseCreate, LicenseUpdate
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

_LOAD_OPTIONS = (selectinload(License.company), selectinload(License.provider))


def list_licenses(
    db: Session,
    *,
    q: str | None = None,
    billing_cycle: str | None = None,
    company_id: int | None = None,
    renewing_before: date | None = None,
    include_deleted: bool = False,
    page: int = 1,
    per_page: int = 50,
) -> tuple[list[License], int]:
    stmt = select(License)
    if not include_deleted:
        stmt = stmt.where(License.deleted_at.is_(None))
    if q:
        like = f"%{q}%"
        stmt = stmt.outerjoin(Vendor, Vendor.id == License.provider_id).where(
            or_(License.software_name.ilike(like), Vendor.name.ilike(like))
        )
    if billing_cycle:
        stmt = stmt.where(License.billing_cycle == billing_cycle)
    if company_id:
        stmt = stmt.where(License.company_id == company_id)
    if renewing_before:
        stmt = stmt.where(License.renewal_date.is_not(None), License.renewal_date < renewing_before)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    stmt = (
        stmt.options(*_LOAD_OPTIONS)
        .order_by(License.updated_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    return list(db.scalars(stmt).all()), total


def get_license(db: Session, license_id: int) -> License:
    license = db.get(License, license_id, options=_LOAD_OPTIONS)
    if license is None:
        problem(404, f"License {license_id} not found.")
    return license


def _computed_total(data: dict) -> Decimal | None:
    if (
        data.get("license_model") == "per_user"
        and data.get("cost_per_user") is not None
        and data.get("seat_count") is not None
    ):
        return Decimal(str(data["cost_per_user"])) * data["seat_count"]
    return None


def create_license(db: Session, payload: LicenseCreate, actor: Actor) -> License:
    data = payload.model_dump()
    if data.get("total_cost") is None:
        data["total_cost"] = _computed_total(data)
    license = License(**data)
    db.add(license)
    db.flush()
    write_audit(db, actor, "create", "license", license.id, build_diff({}, data))
    db.commit()
    return get_license(db, license.id)


def update_license(db: Session, license_id: int, payload: LicenseUpdate, actor: Actor) -> License:
    license = get_license(db, license_id)
    data = payload.model_dump(exclude_unset=True)
    if "total_cost" not in data and {"license_model", "cost_per_user", "seat_count"} & set(data):
        effective = {
            "license_model": data.get("license_model", license.license_model),
            "cost_per_user": data.get("cost_per_user", license.cost_per_user),
            "seat_count": data.get("seat_count", license.seat_count),
        }
        computed = _computed_total(effective)
        if computed is not None:
            data["total_cost"] = computed
    before = {key: getattr(license, key) for key in data}
    for key, value in data.items():
        setattr(license, key, value)
    diff = build_diff(before, data)
    if diff["after"]:
        write_audit(db, actor, "update", "license", license.id, diff)
    db.commit()
    return get_license(db, license.id)


def soft_delete_license(db: Session, license_id: int, actor: Actor) -> None:
    license = get_license(db, license_id)
    if license.deleted_at is not None:
        return
    license.deleted_at = utcnow()
    write_audit(
        db, actor, "delete", "license", license.id,
        build_diff({"deleted_at": None}, {"deleted_at": license.deleted_at}),
    )
    db.commit()
