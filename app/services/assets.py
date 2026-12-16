import logging
import re
import secrets

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.constants import ASSET_CONDITIONS, ASSET_STATUSES
from app.errors import problem
from app.models import (
    Asset,
    Assignment,
    AuditLog,
    Category,
    Company,
    ComputerDetail,
    Location,
    Person,
    Vendor,
    utcnow,
)
from app.schemas.assets import AssetCreate, AssetRead, AssetUpdate
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor
from app.services.lookups import validate_references
from app.services.stats import asset_attention_filter
from app.services.webhooks import emit

# Mirror of app.services.sync.SYNCED_HINT_FIELD; duplicated here (as a plain string)
# to avoid a circular import between the sync engine and this module. When the user
# picks a category via bulk edit we clear this key so the sync engine treats the new
# category as a user override and never auto-reverts it (see sync._maybe_correct_category).
SYNCED_CATEGORY_HINT = "synced_category_hint"

# Mirror of app.services.sync.ASSIGNMENT_SYNC_IGNORED_FLAG, duplicated for the same
# reason as above. Truthy on an asset means the sync engine skips its upstream
# device->user binding entirely, so a manual return/reassignment sticks instead of
# being re-created on the next run (see sync._sync_assignment).
ASSIGNMENT_SYNC_IGNORED = "assignment_sync_ignored"
SHARED_DEVICE = "shared_device"

SORTABLE_COLUMNS = {
    "updated_at": Asset.updated_at,
    "created_at": Asset.created_at,
    "asset_tag": Asset.asset_tag,
    "name": Asset.name,
    "status": Asset.status,
}

_LIST_LOAD_OPTIONS = (
    selectinload(Asset.category),
    selectinload(Asset.vendor),
    selectinload(Asset.location),
    selectinload(Asset.company),
    selectinload(Asset._current_assignment).selectinload(Assignment.person),
)
_LOAD_OPTIONS = (*_LIST_LOAD_OPTIONS[:-1],
                 selectinload(Asset.assignments).selectinload(Assignment.person))

#: Single-asset loads (detail/edit/label/assign) additionally pull the 1:1
#: computer_detail row so the detail page's System info tab never lazy-loads it.
_DETAIL_LOAD_OPTIONS = (*_LOAD_OPTIONS, selectinload(Asset.computer_detail))


def _assets_query(db: Session, filters: dict):
    """Build the filtered (unordered, unpaginated) Asset select shared by list_assets
    and the CSV export, so filter logic lives in exactly one place."""
    stmt = select(Asset)
    if not filters.get("include_deleted"):
        stmt = stmt.where(Asset.deleted_at.is_(None))
    if filters.get("attention"):
        stmt = stmt.where(asset_attention_filter(filters["attention"]))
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
    attention: str | None = None,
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
            "attention": attention,
            "include_deleted": include_deleted,
        },
    )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0

    descending = sort.startswith("-")
    column = SORTABLE_COLUMNS.get(sort.lstrip("-"))
    if column is None:
        problem(422, f"Unsupported sort field {sort!r}.")
    stmt = stmt.order_by(column.desc() if descending else column.asc(),
                         Asset.id.desc() if descending else Asset.id.asc())
    stmt = stmt.options(*_LIST_LOAD_OPTIONS).offset((page - 1) * per_page).limit(per_page)
    return list(db.scalars(stmt).all()), total


def get_asset(db: Session, asset_id: int, *, include_deleted: bool = True) -> Asset:
    asset = db.get(Asset, asset_id, options=_DETAIL_LOAD_OPTIONS)
    if asset is None or (not include_deleted and asset.deleted_at is not None):
        problem(404, f"Asset {asset_id} not found.")
    return asset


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


logger = logging.getLogger(__name__)

DEFAULT_TAG_PREFIX = "AT"
_TAG_PREFIX_RE = re.compile(r"[A-Za-z0-9]{1,8}")
#: Bound on the collision-retry loop. With 4 bytes (2^32) of entropy a single
#: collision is already vanishingly unlikely, so exhausting this is practically
#: unreachable — it exists only so a pathological state raises instead of looping.
_MAX_TAG_ATTEMPTS = 10_000


def _validated_tag_prefix() -> str:
    """Return the configured ``ASSET_TAG_PREFIX`` normalized for use in a tag.

    Stripped, uppercased, and required to be 1-8 ASCII alphanumerics; anything
    else falls back to ``AT`` with a logged warning so a misconfiguration never
    breaks asset creation.
    """
    raw = get_settings().asset_tag_prefix
    cleaned = (raw or "").strip()
    if _TAG_PREFIX_RE.fullmatch(cleaned):
        return cleaned.upper()
    logger.warning(
        "Invalid ASSET_TAG_PREFIX %r (expected 1-8 alphanumeric chars); "
        "falling back to %r.",
        raw,
        DEFAULT_TAG_PREFIX,
    )
    return DEFAULT_TAG_PREFIX


def next_asset_tag(db: Session) -> str:
    """Generate a unique random asset tag ``<PREFIX>-XXXXXXXX`` (8 hex chars).

    The prefix is validated ``ASSET_TAG_PREFIX`` (default ``AT``). Random hex
    tags avoid leaking fleet size and never collide with legacy sequential
    ``IT-####`` tags, which are left untouched. Retries on the astronomically
    unlikely collision and raises a 500 if it somehow cannot find a free tag.
    """
    prefix = _validated_tag_prefix()
    for _ in range(_MAX_TAG_ATTEMPTS):
        candidate = f"{prefix}-{secrets.token_hex(4).upper()}"
        if db.scalar(select(Asset.id).where(Asset.asset_tag == candidate)) is None:
            return candidate
    problem(500, "Could not generate a unique asset tag; please retry.")


# Backwards-compatible alias (previously private; also used by the sync engine).
_next_asset_tag = next_asset_tag


def stage_asset(db: Session, payload: AssetCreate, actor: Actor) -> Asset:
    """Validate, insert and audit within the caller's transaction."""
    data = payload.model_dump()
    if data["status"] == "assigned":
        problem(409, "Use the assign flow to assign an asset.")
    validate_references(db, data, category_id=Category, vendor_id=Vendor,
                        location_id=Location, company_id=Company)
    if not data.get("asset_tag"):
        data["asset_tag"] = _next_asset_tag(db)
    _check_unique(db, asset_tag=data["asset_tag"], serial_number=data.get("serial_number"))
    asset = Asset(**data)
    db.add(asset)
    db.flush()
    write_audit(db, actor, "create", "asset", asset.id, build_diff({}, data))
    return asset


def create_asset(db: Session, payload: AssetCreate, actor: Actor) -> Asset:
    asset = stage_asset(db, payload, actor)
    db.commit()
    asset = get_asset(db, asset.id)
    emit("asset.created", AssetRead.from_model(asset).model_dump(mode="json"))
    return asset


def _lock_assets(db: Session, ids: list[int]) -> None:
    # A no-op write serializes lifecycle changes on both SQLite and Postgres.
    # Lock batches in ID order so overlapping bulk actions cannot deadlock.
    for asset_id in sorted(set(ids)):
        db.execute(update(Asset).where(Asset.id == asset_id).values(
            updated_at=Asset.updated_at
        ).execution_options(synchronize_session=False))


def _asset_for_update(db: Session, asset_id: int, *, include_deleted: bool = False) -> Asset:
    _lock_assets(db, [asset_id])
    asset = get_asset(db, asset_id)
    db.refresh(asset)
    if not include_deleted and asset.deleted_at is not None:
        problem(404, f"Asset {asset_id} not found.")
    return asset


def update_asset(db: Session, asset_id: int, payload: AssetUpdate, actor: Actor) -> Asset:
    asset = _asset_for_update(db, asset_id)
    data = payload.model_dump(exclude_unset=True)
    if "status" in data:
        _validate_status_change(db, asset, data["status"])
    validate_references(db, data, category_id=Category, vendor_id=Vendor,
                        location_id=Location, company_id=Company)
    _check_unique(
        db,
        asset_tag=data.get("asset_tag"),
        serial_number=data.get("serial_number"),
        exclude_id=asset.id,
    )
    if "custom_fields" in data and (asset.custom_fields or {}).get(SHARED_DEVICE):
        data["custom_fields"][SHARED_DEVICE] = True  # Only the explicit action resumes auto-assignment.
    if asset.source == "jumpcloud" and data.get("category_id", asset.category_id) != asset.category_id:
        # As in bulk edit, a manual category revokes the sync engine's ownership.
        fields = dict(data.get("custom_fields", asset.custom_fields) or {})
        fields.pop(SYNCED_CATEGORY_HINT, None)
        data["custom_fields"] = fields
    before = {key: getattr(asset, key) for key in data}
    for key, value in data.items():
        setattr(asset, key, value)
    diff = build_diff(before, data)
    if diff["after"]:
        write_audit(db, actor, "update", "asset", asset.id, diff)
    db.commit()
    return get_asset(db, asset.id)


def soft_delete_asset(db: Session, asset_id: int, actor: Actor) -> None:
    asset = _asset_for_update(db, asset_id, include_deleted=True)
    if asset.deleted_at is not None:
        return
    _require_return(db, asset)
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


#: Statuses an asset can never be assigned from (shared by the API assign flow,
#: which turns them into a 409, and the sync engine, which skips with a log line).
UNASSIGNABLE_STATUSES = ("retired", "disposed")


def _require_return(db: Session, asset: Asset) -> None:
    if _open_assignment(db, asset.id) is not None:
        problem(409, f"Asset {asset.asset_tag} already has an open assignment. Return it first.")


def _validate_status_change(db: Session, asset: Asset, status: str) -> None:
    if status == "assigned" and _open_assignment(db, asset.id) is None:
        problem(409, "Use the assign flow to assign an asset.")
    if status in _ASSIGNMENT_BLOCKING_STATUSES:
        _require_return(db, asset)


def apply_assignment(
    db: Session, asset: Asset, person: Person, note: str | None, actor: Actor,
    *, require_stock: bool = False,
) -> Assignment:
    """Core assign mechanics: create the assignment row, flip the status to
    ``assigned`` and write the audit entry. Shared by :func:`assign_asset` and
    the sync engine's device-binding step so the rules live in one place.

    Does not commit or emit webhooks. All callers share the same guards.
    """
    asset = _asset_for_update(db, asset.id)
    if require_stock and (
        asset.status != "in_stock" or (asset.custom_fields or {}).get(ASSIGNMENT_SYNC_IGNORED)
        or (asset.custom_fields or {}).get(SHARED_DEVICE)
    ):
        problem(409, "Asset eligibility changed during sync; retry after review.")
    db.refresh(person, attribute_names=["is_active"])
    if asset.status in UNASSIGNABLE_STATUSES:
        problem(409, f"Asset {asset.asset_tag} is {asset.status} and cannot be assigned.")
    if not person.is_active:
        problem(409, f"Person {person.full_name!r} is inactive and cannot receive assignments.")
    _require_return(db, asset)
    before_status = asset.status
    assignment = Assignment(person_id=person.id, assigned_by=actor.label, note=note)
    assignment.asset = asset
    db.add(assignment)
    asset.status = "assigned"
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if "uq_assignment_open_asset" in str(exc.orig) or "assignment.asset_id" in str(exc.orig):
            problem(409, "Asset already has an open assignment. Refresh and try again.")
        raise
    write_audit(
        db, actor, "assign", "asset", asset.id,
        build_diff(
            {"status": before_status, "assigned_to": None},
            {"status": "assigned", "assigned_to": person.id},
        ),
    )
    return assignment


def assign_asset(
    db: Session, asset_id: int, person_id: int, note: str | None, actor: Actor
) -> Asset:
    asset = get_asset(db, asset_id, include_deleted=False)
    person = db.get(Person, person_id)
    if person is None:
        problem(404, f"Person {person_id} not found.")
    apply_assignment(db, asset, person, note, actor)
    db.commit()
    asset = get_asset(db, asset.id)
    emit("asset.assigned", AssetRead.from_model(asset).model_dump(mode="json"))
    return asset


def return_asset(db: Session, asset_id: int, actor: Actor) -> Asset:
    asset = _asset_for_update(db, asset_id)
    assignment = _open_assignment(db, asset.id)
    if assignment is None:
        problem(409, f"Asset {asset.asset_tag} has no open assignment to return.")
    before_status = asset.status
    assignment.returned_at = utcnow()
    asset.status = "in_stock"
    # An unchanged upstream binding must not immediately undo a physical return.
    if asset.source == "jumpcloud" and not (asset.custom_fields or {}).get(ASSIGNMENT_SYNC_IGNORED):
        asset.custom_fields = {**(asset.custom_fields or {}), ASSIGNMENT_SYNC_IGNORED: True}
        write_audit(db, actor, "update", "asset", asset.id,
                    build_diff({ASSIGNMENT_SYNC_IGNORED: False}, {ASSIGNMENT_SYNC_IGNORED: True}))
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


def reassign_asset(
    db: Session, asset_id: int, person_id: int, note: str | None, actor: Actor
) -> Asset:
    """Hand an already-assigned asset straight to a different person.

    Equivalent to Return-then-Assign, but in a single transaction so the asset is
    never briefly unassigned for anyone else to grab (and the operator never has
    to remember the second step). Refuses (409) when there is nothing to hand
    over — plain :func:`assign_asset` owns that case — and when the new holder is
    the current one.

    Audit: two entries, exactly the pair the two-step flow would leave behind — a
    ``return`` (old holder -> none) followed by an ``assign`` (none -> new
    holder), so the history tab reads as a coherent chain. The transient
    ``in_stock`` status only exists inside the transaction; a caller never sees
    it. As with the two-step flow, a non-``assigned`` status on an assigned asset
    (e.g. ``in_repair``) ends up as ``assigned``.

    Webhooks: both ``asset.returned`` and ``asset.assigned`` fire post-commit, so
    subscribers tracking holders see the full transition rather than a silent
    swap. Both carry the same fresh post-commit snapshot (i.e. already showing
    the new holder) — the pair is one event, and the previous holder is on the
    assignment history.
    """
    asset = _asset_for_update(db, asset_id)
    assignment = _open_assignment(db, asset.id)
    if assignment is None:
        problem(
            409,
            f"Asset {asset.asset_tag} has no open assignment to reassign; assign it instead.",
        )
    # Defensive: an assigned asset should never be retired/disposed, but if some
    # path ever produced that state we must not quietly re-bless it as assigned.
    if asset.status in UNASSIGNABLE_STATUSES:
        problem(409, f"Asset {asset.asset_tag} is {asset.status} and cannot be reassigned.")
    person = db.get(Person, person_id)
    if person is None:
        problem(404, f"Person {person_id} not found.")
    if not person.is_active:
        problem(409, f"Person {person.full_name!r} is inactive and cannot receive assignments.")
    if assignment.person_id == person.id:
        problem(
            409,
            f"Asset {asset.asset_tag} is already assigned to {person.full_name}; "
            f"choose a different person.",
        )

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
    apply_assignment(db, asset, person, note, actor)
    db.commit()
    asset = get_asset(db, asset.id)
    snapshot = AssetRead.from_model(asset).model_dump(mode="json")
    emit("asset.returned", snapshot)
    emit("asset.assigned", snapshot)
    return asset


def set_shared_device(db: Session, asset_id: int, shared: bool, actor: Actor) -> Asset:
    """Shared equipment retains its current custodian and any independent sync opt-out."""
    asset = _asset_for_update(db, asset_id)
    fields = dict(asset.custom_fields or {})
    if bool(fields.get(SHARED_DEVICE)) == shared:
        return asset
    if shared:
        fields[SHARED_DEVICE] = True
    else:
        fields.pop(SHARED_DEVICE, None)
    asset.custom_fields = fields
    write_audit(db, actor, "update", "asset", asset.id,
                build_diff({SHARED_DEVICE: not shared}, {SHARED_DEVICE: shared}))
    db.commit()
    return asset


def set_assignment_sync_ignored(
    db: Session, asset_id: int, ignored: bool, actor: Actor
) -> Asset:
    """Detach (or re-attach) an asset's assignment from its connector binding.

    With the flag set the sync engine skips this asset's upstream device->user
    binding, so a deliberate manual return or reassignment is no longer undone
    on the next run. Clearing it removes the key outright (rather than storing
    ``False``), matching how :func:`bulk_update` strips ``SYNCED_CATEGORY_HINT``.

    Idempotent: setting the value the asset already has writes no audit entry
    and no row. Emits no webhook — this is asset configuration, not a lifecycle
    event. Works on any asset; it is simply inert on manual ones, which have no
    upstream binding.
    """
    asset = get_asset(db, asset_id)
    fields = dict(asset.custom_fields or {})
    current = bool(fields.get(ASSIGNMENT_SYNC_IGNORED))
    if current == ignored:
        return asset
    if ignored:
        fields[ASSIGNMENT_SYNC_IGNORED] = True
    else:
        fields.pop(ASSIGNMENT_SYNC_IGNORED, None)
    asset.custom_fields = fields
    write_audit(
        db, actor, "update", "asset", asset.id,
        build_diff({ASSIGNMENT_SYNC_IGNORED: current}, {ASSIGNMENT_SYNC_IGNORED: ignored}),
    )
    db.commit()
    return get_asset(db, asset.id)


# --- Bulk actions ----------------------------------------------------------------

#: Statuses that are incompatible with an open assignment. Setting any of these on
#: an actively-assigned asset via bulk is refused (409); "in_repair" is allowed and
#: keeps the assignment, "assigned" is refused outright (must use the assign flow).
_ASSIGNMENT_BLOCKING_STATUSES = ("in_stock", "retired", "disposed", "lost")


def _load_bulk_targets(db: Session, ids: list[int], *, include_deleted: bool) -> list[Asset]:
    """Load every requested asset (dedup, order-preserving); 404 listing any that are
    missing (and, unless ``include_deleted``, soft-deleted)."""
    unique_ids = list(dict.fromkeys(ids))
    _lock_assets(db, unique_ids)
    stmt = (select(Asset).where(Asset.id.in_(unique_ids)).options(*_LOAD_OPTIONS)
            .execution_options(populate_existing=True))
    if not include_deleted:
        stmt = stmt.where(Asset.deleted_at.is_(None))
    by_id = {asset.id: asset for asset in db.scalars(stmt).all()}
    missing = [asset_id for asset_id in unique_ids if asset_id not in by_id]
    if missing:
        joined = ", ".join(str(asset_id) for asset_id in missing)
        problem(404, f"Asset(s) not found: {joined}.")
    return [by_id[asset_id] for asset_id in unique_ids]


def bulk_update(
    db: Session,
    ids: list[int],
    actor: Actor,
    *,
    status: str | None = None,
    category_id: int | None = None,
    location_id: int | None = None,
    company_id: int | None = None,
    condition: str | None = None,
) -> dict[str, int]:
    """Apply status/category/location/company/condition to many assets at once,
    with per-asset audit.

    Rules (all surfaced as problem+json):
      * at least one field required                              -> 400
      * missing / soft-deleted target ids                        -> 404
      * category_id / location_id / company_id must exist        -> 404
      * status must be a known asset status                      -> 422
      * condition must be a known asset condition                -> 422
      * status == "assigned" (assign flow only)                  -> 409
      * in_stock/retired/disposed/lost on an actively-assigned
        asset (must be returned first) -> 409 listing the tags
    """
    if (
        status is None
        and category_id is None
        and location_id is None
        and company_id is None
        and condition is None
    ):
        problem(
            400,
            "Provide at least one of status, category_id, location_id, company_id, or condition.",
        )
    if status is not None and status not in ASSET_STATUSES:
        problem(422, f"Unknown status {status!r}.")
    if status == "assigned":
        problem(409, "Bulk status change to 'assigned' is not allowed; use the assign flow.")
    if condition is not None and condition not in ASSET_CONDITIONS:
        problem(422, f"Unknown condition {condition!r}.")
    if category_id is not None and db.get(Category, category_id) is None:
        problem(404, f"Category {category_id} not found.")
    if location_id is not None and db.get(Location, location_id) is None:
        problem(404, f"Location {location_id} not found.")
    if company_id is not None and db.get(Company, company_id) is None:
        problem(404, f"Company {company_id} not found.")

    assets = _load_bulk_targets(db, ids, include_deleted=False)

    if status in _ASSIGNMENT_BLOCKING_STATUSES:
        blocked = [asset.asset_tag for asset in assets if asset.open_assignment is not None]
        if blocked:
            problem(
                409,
                f"Cannot set status to '{status}' on actively-assigned asset(s): "
                f"{', '.join(blocked)}. Return them first.",
            )

    updated = 0
    skipped = 0
    for asset in assets:
        data: dict = {}
        if status is not None:
            data["status"] = status
        if category_id is not None:
            data["category_id"] = category_id
            # A user-chosen category is an override: drop the sync hint so the sync
            # engine won't auto-revert it (see sync._maybe_correct_category).
            if SYNCED_CATEGORY_HINT in (asset.custom_fields or {}):
                data["custom_fields"] = {
                    key: value
                    for key, value in asset.custom_fields.items()
                    if key != SYNCED_CATEGORY_HINT
                }
        if location_id is not None:
            data["location_id"] = location_id
        if company_id is not None:
            data["company_id"] = company_id
        if condition is not None:
            data["condition"] = condition

        before = {key: getattr(asset, key) for key in data}
        diff = build_diff(before, data)
        if not diff["after"]:  # nothing actually changes on this asset
            skipped += 1
            continue
        for key, value in data.items():
            setattr(asset, key, value)
        write_audit(db, actor, "update", "asset", asset.id, diff)
        updated += 1

    db.commit()
    return {"updated": updated, "skipped": skipped}


def bulk_soft_delete(db: Session, ids: list[int], actor: Actor) -> dict[str, int]:
    """Delete unassigned assets atomically; already-deleted IDs are skipped."""
    assets = _load_bulk_targets(db, ids, include_deleted=True)
    for asset in assets:
        if asset.deleted_at is None:
            _require_return(db, asset)
    deleted = 0
    for asset in assets:
        if asset.deleted_at is not None:
            continue
        asset.deleted_at = utcnow()
        write_audit(
            db, actor, "delete", "asset", asset.id,
            build_diff({"deleted_at": None}, {"deleted_at": asset.deleted_at}),
        )
        deleted += 1
    db.commit()
    return {"deleted": deleted}


def bulk_assign(db: Session, ids: list[int], person_id: int, actor: Actor) -> dict[str, int]:
    """Assign many assets to one person at once, with per-asset audit + status flip.

    Rules (all surfaced as problem+json, mirroring bulk_update's tag-listing style):
      * missing / soft-deleted target ids            -> 404
      * person must exist                            -> 404
      * person must be active                        -> 409
      * every target must have no open assignment and
        not be retired/disposed -> 409 listing the blocking tags

    Atomic: all rules are checked before any assignment is created, so a single
    blocking target means nothing is assigned. Reuses :func:`apply_assignment`, so
    the per-asset assign rules (status flip, audit) live in exactly one place. Like
    the sync engine's binding step (and the other bulk actions), it emits no
    per-asset webhook to avoid flooding subscribers on a batch operation.
    """
    assets = _load_bulk_targets(db, ids, include_deleted=False)

    person = db.get(Person, person_id)
    if person is None:
        problem(404, f"Person {person_id} not found.")
    if not person.is_active:
        problem(409, f"Person {person.full_name!r} is inactive and cannot receive assignments.")

    blocked = [
        asset.asset_tag
        for asset in assets
        if asset.open_assignment is not None or asset.status in UNASSIGNABLE_STATUSES
    ]
    if blocked:
        problem(
            409,
            f"Cannot assign asset(s) that are already assigned or retired/disposed: "
            f"{', '.join(blocked)}. Return or restore them first.",
        )

    for asset in assets:
        apply_assignment(db, asset, person, None, actor)
    db.commit()
    return {"assigned": len(assets)}


def asset_history(
    db: Session, asset_id: int, *, asset: Asset | None = None
) -> tuple[list[Assignment], list[AuditLog]]:
    """Assignments (already eager-loaded on the asset) + the asset's audit entries.

    Pass the preloaded asset from the web detail route to avoid a second
    get_asset round trip; the API route calls without one and pays the load.
    """
    if asset is None:
        asset = get_asset(db, asset_id)
    audit = list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "asset", AuditLog.entity_id == asset.id)
            .order_by(AuditLog.id.desc())
        ).all()
    )
    return asset.assignments, audit
