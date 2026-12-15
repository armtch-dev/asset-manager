from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.models import Company, License, Vendor, utcnow
from app.schemas.licenses import LicenseCreate, LicenseUpdate
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor
from app.services.lookups import validate_references
from app.services.stats import license_renewal_filter

_LOAD_OPTIONS = (selectinload(License.company), selectinload(License.provider))


def _licenses_query(db: Session, filters: dict):
    stmt = select(License)
    if not filters.get("include_deleted"):
        stmt = stmt.where(License.deleted_at.is_(None))
    q = filters.get("q")
    if q:
        like = f"%{q}%"
        stmt = stmt.outerjoin(Vendor, Vendor.id == License.provider_id).where(
            or_(License.software_name.ilike(like), Vendor.name.ilike(like))
        )
    if filters.get("billing_cycle"):
        stmt = stmt.where(License.billing_cycle == filters["billing_cycle"])
    if filters.get("company_id"):
        stmt = stmt.where(License.company_id == filters["company_id"])
    if filters.get("renewing_before"):
        stmt = stmt.where(License.renewal_date < filters["renewing_before"])
    if filters.get("renewals_due"):
        stmt = stmt.where(license_renewal_filter())
    return stmt


def list_licenses(
    db: Session,
    *,
    q: str | None = None,
    billing_cycle: str | None = None,
    company_id: int | None = None,
    renewing_before: date | None = None,
    include_deleted: bool = False,
    renewals_due: bool = False,
    page: int = 1,
    per_page: int = 50,
) -> tuple[list[License], int]:
    stmt = _licenses_query(db, {
        "q": q, "billing_cycle": billing_cycle, "company_id": company_id,
        "renewing_before": renewing_before, "include_deleted": include_deleted,
        "renewals_due": renewals_due,
    })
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
        total = Decimal(str(data["cost_per_user"])) * data["seat_count"]
        if total > Decimal("9999999999.99"):
            problem(422, "seat_count: Reduce the seats or price to keep the total under 10 billion.")
        return total
    return None


def has_manual_total(license: License) -> bool:
    """Only show a per-user calculation if it explains the saved amount."""
    return (
        license.license_model == "per_user"
        and license.total_cost is not None
        and (
            license.cost_per_user is None
            or license.seat_count is None
            or license.cost_per_user * license.seat_count != license.total_cost
        )
    )


def create_license(db: Session, payload: LicenseCreate, actor: Actor) -> License:
    data = payload.model_dump()
    validate_references(db, data, company_id=Company, provider_id=Vendor)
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
    validate_references(db, data, company_id=Company, provider_id=Vendor)
    model = data.get("license_model", license.license_model)
    if model == "per_license" and model != license.license_model:
        data.update(cost_per_user=None, seat_count=None)
        data.setdefault("total_cost", None)
    elif model == "per_user" and "total_cost" not in data:
        cost = data.get("cost_per_user", license.cost_per_user)
        seats = data.get("seat_count", license.seat_count)
        cost = Decimal(str(cost)) if cost is not None else None
        # Full HTML forms resubmit unchanged prices. Keep an explicit total until inputs change.
        if (model, seats, cost) != (license.license_model, license.seat_count, license.cost_per_user):
            data["total_cost"] = _computed_total({
                "license_model": model, "cost_per_user": cost, "seat_count": seats,
            })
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
