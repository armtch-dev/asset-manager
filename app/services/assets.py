from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.models import Asset, Assignment, AuditLog, Category, ComputerDetail, Person, utcnow
from app.schemas.assets import AssetCreate, AssetRead, AssetUpdate
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor
from app.services.webhooks import emit

SORTABLE_COLUMNS = {
    "updated_at": Asset.updated_at,
    "created_at": Asset.created_at,
    "asset_tag": Asset.asset_tag,
    "name": Asset.name,
    "status": Asset.status,
}

_LOAD_OPTIONS = (
    selectinload(Asset.category),
    selectinload(Asset.vendor),
    selectinload(Asset.location),
    selectinload(Asset.company),
    selectinload(Asset.assignments).selectinload(Assignment.person),
)


def _assets_query(db: Session, filters: dict):
    """Build the filtered (unordered, unpaginated) Asset select shared by list_assets
    and the CSV export, so filter logic lives in exactly one place."""
    stmt = select(Asset)
    if not filters.get("include_deleted"):
        stmt = stmt.where(Asset.deleted_at.is_(None))
    q = filters.get("q")
    if q:
        like = f"%{q}%"
        stmt = stmt.outerjoin(ComputerDetail, ComputerDetail.asset_id == Asset.id).where(
            or_(
                Asset.asset_tag.ilike(like),
                Asset.serial_number.ilike(like),
                Asset.name.ilike(like),
                Asset.model.ilike(like),
                ComputerDetail.hostname.ilike(like),
            )
        )
    if filters.get("status"):
        stmt = stmt.where(Asset.status == filters["status"])
    if filters.get("category_id"):
        stmt = stmt.where(Asset.category_id == filters["category_id"])
    if filters.get("company_id"):
        stmt = stmt.where(Asset.company_id == filters["company_id"])
    if filters.get("location_id"):
        stmt = stmt.where(Asset.location_id == filters["location_id"])
    if filters.get("vendor_id"):
        stmt = stmt.where(Asset.vendor_id == filters["vendor_id"])
    if filters.get("condition"):
        stmt = stmt.where(Asset.condition == filters["condition"])
    if filters.get("source"):
        stmt = stmt.where(Asset.source == filters["source"])
    if filters.get("brand"):
        stmt = stmt.where(Asset.brand.ilike(f"%{filters['brand']}%"))
    if filters.get("assigned_to"):
        stmt = stmt.join(Assignment, Assignment.asset_id == Asset.id).where(
            Assignment.person_id == filters["assigned_to"], Assignment.returned_at.is_(None)
        )
    return stmt


def list_assets(
    db: Session,
    *,
    q: str | None = None,
    status: str | None = None,
    category_id: int | None = None,
    assigned_to: int | None = None,
    company_id: int | None = None,
    location_id: int | None = None,
    vendor_id: int | None = None,
    condition: str | None = None,
    source: str | None = None,
    brand: str | None = None,
    include_deleted: bool = False,
    page: int = 1,
    per_page: int = 50,
    sort: str = "-updated_at",
) -> tuple[list[Asset], int]:
    stmt = _assets_query(
        db,
        {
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
            "include_deleted": include_deleted,
        },
    )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0

    descending = sort.startswith("-")
    column = SORTABLE_COLUMNS.get(sort.lstrip("-"))
    if column is None:
        problem(422, f"Unsupported sort field {sort!r}.")
    stmt = stmt.order_by(column.desc() if descending else column.asc())
    stmt = stmt.options(*_LOAD_OPTIONS).offset((page - 1) * per_page).limit(per_page)
    return list(db.scalars(stmt).all()), total


def get_asset(db: Session, asset_id: int, *, include_deleted: bool = True) -> Asset:
    asset = db.get(Asset, asset_id, options=_LOAD_OPTIONS)
    if asset is None or (not include_deleted and asset.deleted_at is not None):
        problem(404, f"Asset {asset_id} not found.")
    return asset


def _validate_category(db: Session, category_id: int) -> None:
    if db.get(Category, category_id) is None:
        problem(422, f"Category {category_id} does not exist.")


def _check_unique(
    db: Session, *, asset_tag: str | None = None, serial_number: str | None = None,
    exclude_id: int | None = None,
) -> None:
    if asset_tag is not None:
        stmt = select(Asset.id).where(Asset.asset_tag == asset_tag)
        if exclude_id:
            stmt = stmt.where(Asset.id != exclude_id)
        if db.scalar(stmt) is not None:
            problem(409, f"Asset tag {asset_tag!r} is already in use.")
    if serial_number is not None:
        stmt = select(Asset.id).where(Asset.serial_number == serial_number)
        if exclude_id:
            stmt = stmt.where(Asset.id != exclude_id)
        if db.scalar(stmt) is not None:
            problem(409, f"Serial number {serial_number!r} is already in use.")


def next_asset_tag(db: Session) -> str:
    n = (db.scalar(select(func.max(Asset.id))) or 0) + 1
    while True:
        tag = f"IT-{n:04d}"
        if db.scalar(select(Asset.id).where(Asset.asset_tag == tag)) is None:
            return tag
        n += 1


# Backwards-compatible alias (previously private; also used by the sync engine).
_next_asset_tag = next_asset_tag


def create_asset(db: Session, payload: AssetCreate, actor: Actor) -> Asset:
    data = payload.model_dump()
    _validate_category(db, data["category_id"])
    if not data.get("asset_tag"):
        data["asset_tag"] = _next_asset_tag(db)
    _check_unique(db, asset_tag=data["asset_tag"], serial_number=data.get("serial_number"))
    asset = Asset(**data)
    db.add(asset)
    db.flush()
    write_audit(db, actor, "create", "asset", asset.id, build_diff({}, data))
    db.commit()
    asset = get_asset(db, asset.id)
    emit("asset.created", AssetRead.from_model(asset).model_dump(mode="json"))
    return asset


def update_asset(db: Session, asset_id: int, payload: AssetUpdate, actor: Actor) -> Asset:
    asset = get_asset(db, asset_id)
    data = payload.model_dump(exclude_unset=True)
    if "category_id" in data:
        _validate_category(db, data["category_id"])
    _check_unique(
        db,
        asset_tag=data.get("asset_tag"),
        serial_number=data.get("serial_number"),
        exclude_id=asset.id,
    )
    before = {key: getattr(asset, key) for key in data}
    for key, value in data.items():
        setattr(asset, key, value)
    diff = build_diff(before, data)
    if diff["after"]:
        write_audit(db, actor, "update", "asset", asset.id, diff)
    db.commit()
    return get_asset(db, asset.id)


def soft_delete_asset(db: Session, asset_id: int, actor: Actor) -> None:
    asset = get_asset(db, asset_id)
    if asset.deleted_at is not None:
        return
    asset.deleted_at = utcnow()
    write_audit(
        db, actor, "delete", "asset", asset.id,
        build_diff({"deleted_at": None}, {"deleted_at": asset.deleted_at}),
    )
    db.commit()


def _open_assignment(db: Session, asset_id: int) -> Assignment | None:
    return db.scalar(
        select(Assignment).where(Assignment.asset_id == asset_id, Assignment.returned_at.is_(None))
    )


def assign_asset(
    db: Session, asset_id: int, person_id: int, note: str | None, actor: Actor
) -> Asset:
    asset = get_asset(db, asset_id)
    if asset.status in ("retired", "disposed"):
        problem(409, f"Asset {asset.asset_tag} is {asset.status} and cannot be assigned.")
    if _open_assignment(db, asset.id) is not None:
        problem(409, f"Asset {asset.asset_tag} already has an open assignment.")
    person = db.get(Person, person_id)
    if person is None:
        problem(404, f"Person {person_id} not found.")
    before_status = asset.status
    assignment = Assignment(person_id=person.id, assigned_by=actor.label, note=note)
    assignment.asset = asset
    db.add(assignment)
    asset.status = "assigned"
    write_audit(
        db, actor, "assign", "asset", asset.id,
        build_diff(
            {"status": before_status, "assigned_to": None},
            {"status": "assigned", "assigned_to": person.id},
        ),
    )
    db.commit()
    asset = get_asset(db, asset.id)
    emit("asset.assigned", AssetRead.from_model(asset).model_dump(mode="json"))
    return asset


def return_asset(db: Session, asset_id: int, actor: Actor) -> Asset:
    asset = get_asset(db, asset_id)
    assignment = _open_assignment(db, asset.id)
    if assignment is None:
        problem(409, f"Asset {asset.asset_tag} has no open assignment to return.")
    before_status = asset.status
    assignment.returned_at = utcnow()
    asset.status = "in_stock"
    write_audit(
        db, actor, "return", "asset", asset.id,
        build_diff(
            {"status": before_status, "assigned_to": assignment.person_id},
            {"status": "in_stock", "assigned_to": None},
        ),
    )
    db.commit()
    asset = get_asset(db, asset.id)
    emit("asset.returned", AssetRead.from_model(asset).model_dump(mode="json"))
    return asset


def asset_history(db: Session, asset_id: int) -> tuple[list[Assignment], list[AuditLog]]:
    asset = get_asset(db, asset_id)
    audit = list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "asset", AuditLog.entity_id == asset.id)
            .order_by(AuditLog.id.desc())
        ).all()
    )
    return asset.assignments, audit
