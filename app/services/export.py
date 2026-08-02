import csv
import io
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.models import Asset, Assignment, License, Person
from app.services.assets import _assets_query
from app.services.people import _people_query

ASSET_COLUMNS = (
    "asset_tag", "name", "category", "status", "condition", "brand", "model",
    "serial_number", "assignee", "company", "location", "vendor", "purchase_date",
    "cost", "currency", "warranty_expires", "end_of_life_date", "notes",
)

PERSON_COLUMNS = (
    "full_name", "email", "contract_type", "department", "title", "location",
    "assets_assigned", "status", "source", "notes", "created_at",
)

LICENSE_COLUMNS = (
    "software_name", "company", "provider", "billing_cycle", "license_model",
    "seat_count", "cost_per_user", "total_cost", "currency", "renewal_date",
    "status", "notes",
)


@dataclass(frozen=True)
class Column:
    """One user-selectable list-table column.

    ``key`` is the stable identifier shared by the UI (the ``data-col``
    attribute and the localStorage visibility map) and by the export's
    ``?columns=`` whitelist. ``fields`` are the CSV field names the column
    emits — usually one, but a cell that shows two facts (a person's name with
    their email under it, a cost with its currency) exports both, so the CSV
    carries what the screen shows.
    """

    key: str
    label: str
    fields: tuple[str, ...]
    default: bool = False


#: Assets list catalog: the full ordered set of columns the table can show, and
#: the only keys ``?columns=`` accepts. Starred-in-the-spec defaults first, in
#: the order the table renders them; everything after ``updated`` is opt-in.
#: Lives here (service layer) rather than in app/web so that app/web/assets.py,
#: app/api/export.py and this module can all import it without a cycle — the
#: template and the export whitelist are the same list.
ASSET_TABLE_COLUMNS = (
    Column("tag", "Tag", ("asset_tag",), True),
    Column("name", "Name", ("name",), True),
    Column("type", "Type", ("category",), True),
    Column("status", "Status", ("status",), True),
    Column("assignee", "Assignee", ("assignee",), True),
    Column("location", "Location", ("location",), True),
    Column("eol", "EOL", ("end_of_life_date",), True),
    Column("updated", "Updated", ("updated_at",), True),
    Column("brand", "Brand", ("brand",)),
    Column("model", "Model", ("model",)),
    Column("serial", "Serial", ("serial_number",)),
    Column("vendor", "Vendor", ("vendor",)),
    Column("company", "Company", ("company",)),
    Column("condition", "Condition", ("condition",)),
    Column("source", "Source", ("source",)),
    Column("purchase_date", "Purchased", ("purchase_date",)),
    Column("cost", "Cost", ("cost", "currency")),
    Column("warranty_expires", "Warranty", ("warranty_expires",)),
    Column("created_at", "Created", ("created_at",)),
)

#: People list catalog — same contract as ASSET_TABLE_COLUMNS.
PERSON_TABLE_COLUMNS = (
    Column("name", "Name", ("full_name", "email"), True),
    Column("contract", "Contract", ("contract_type",), True),
    Column("department", "Department", ("department",), True),
    Column("location", "Location", ("location",), True),
    Column("assets", "Assets", ("assets_assigned",), True),
    Column("status", "Status", ("status",), True),
    Column("title", "Title", ("title",)),
    Column("source", "Source", ("source",)),
    Column("created_at", "Created", ("created_at",)),
)


def _timestamp(value) -> str | None:
    return value.isoformat() if value is not None else None


#: field name -> value reader. One dict per entity feeds both the full export
#: (ASSET_COLUMNS / PERSON_COLUMNS) and any ``?columns=`` subset, so the two
#: can never disagree about how a value is rendered.
_ASSET_FIELDS: dict[str, Callable[[Asset], object]] = {
    "asset_tag": lambda a: a.asset_tag,
    "name": lambda a: a.name,
    "category": lambda a: a.category.name if a.category else None,
    "status": lambda a: a.status,
    "condition": lambda a: a.condition,
    "brand": lambda a: a.brand,
    "model": lambda a: a.model,
    "serial_number": lambda a: a.serial_number,
    "assignee": lambda a: a.open_assignment.person.full_name if a.open_assignment else None,
    "company": lambda a: a.company.name if a.company else None,
    "location": lambda a: a.location.name if a.location else None,
    "vendor": lambda a: a.vendor.name if a.vendor else None,
    "purchase_date": lambda a: a.purchase_date,
    "cost": lambda a: a.cost,
    "currency": lambda a: a.currency,
    "warranty_expires": lambda a: a.warranty_expires,
    "end_of_life_date": lambda a: a.end_of_life_date,
    "notes": lambda a: a.notes,
    "source": lambda a: a.source,
    "created_at": lambda a: _timestamp(a.created_at),
    "updated_at": lambda a: _timestamp(a.updated_at),
}

#: Person readers also take the open-assignment count map (see _assigned_counts).
_PERSON_FIELDS: dict[str, Callable[[Person, dict[int, int]], object]] = {
    "full_name": lambda p, counts: p.full_name,
    "email": lambda p, counts: p.email,
    "contract_type": lambda p, counts: p.contract_type,
    "department": lambda p, counts: p.department,
    "title": lambda p, counts: p.title,
    "location": lambda p, counts: p.location.name if p.location else None,
    "assets_assigned": lambda p, counts: counts.get(p.id, 0),
    "status": lambda p, counts: "active" if p.is_active else "inactive",
    "source": lambda p, counts: p.source,
    "notes": lambda p, counts: p.notes,
    "created_at": lambda p, counts: _timestamp(p.created_at),
}


def default_visibility(catalog: Sequence[Column]) -> dict[str, bool]:
    """``{key: shown-by-default}`` — the initial client-side visibility map."""
    return {column.key: column.default for column in catalog}


def select_columns(catalog: Sequence[Column], requested: str | None) -> tuple[Column, ...] | None:
    """Resolve a ``?columns=k1,k2`` value against ``catalog``.

    Returns None when nothing was requested (or the value is blank), which
    keeps the export at its full, complete column set — the plain
    ``/export/*.csv`` contract. Otherwise returns the matching columns in
    *catalog* order, ignoring the order and any duplicates in the request.
    Unknown keys are a 422 rather than a silently narrower file.
    """
    if requested is None:
        return None
    keys = [key.strip() for key in requested.split(",") if key.strip()]
    if not keys:
        return None
    by_key = {column.key: column for column in catalog}
    unknown = [key for key in keys if key not in by_key]
    if unknown:
        problem(
            422,
            f"Unknown export column(s): {', '.join(unknown)}. "
            f"Valid columns: {', '.join(by_key)}.",
        )
    chosen = set(keys)
    return tuple(column for column in catalog if column.key in chosen)


def _fields_for(columns: Sequence[Column] | None, full: Sequence[str]) -> list[str]:
    if columns is None:
        return list(full)
    return [field for column in columns for field in column.fields]


def _csv_line(row: list) -> str:
    buffer = io.StringIO()
    csv.writer(buffer).writerow(["" if value is None else value for value in row])
    return buffer.getvalue()


def assets_csv(
    db: Session, filters: dict | None = None, columns: Sequence[Column] | None = None
) -> Iterator[str]:
    fields = _fields_for(columns, ASSET_COLUMNS)
    yield _csv_line(fields)
    stmt = (
        _assets_query(db, filters or {})
        .options(
            selectinload(Asset.category),
            selectinload(Asset.company),
            selectinload(Asset.location),
            selectinload(Asset.vendor),
            selectinload(Asset.assignments).selectinload(Assignment.person),
        )
        .order_by(Asset.asset_tag.asc())
    )
    for asset in db.scalars(stmt):
        yield _csv_line([_ASSET_FIELDS[field](asset) for field in fields])


def _assigned_counts(db: Session) -> dict[int, int]:
    """Open (unreturned) assignment count per person, in one grouped query."""
    rows = db.execute(
        select(Assignment.person_id, func.count(Assignment.id))
        .where(Assignment.returned_at.is_(None))
        .group_by(Assignment.person_id)
    ).all()
    return dict(rows)


def people_csv(
    db: Session, filters: dict | None = None, columns: Sequence[Column] | None = None
) -> Iterator[str]:
    fields = _fields_for(columns, PERSON_COLUMNS)
    yield _csv_line(fields)
    counts = _assigned_counts(db) if "assets_assigned" in fields else {}
    stmt = (
        _people_query(db, filters or {})
        .options(selectinload(Person.location))
        .order_by(Person.full_name.asc())
    )
    for person in db.scalars(stmt):
        yield _csv_line([_PERSON_FIELDS[field](person, counts) for field in fields])


def licenses_csv(db: Session) -> Iterator[str]:
    yield _csv_line(list(LICENSE_COLUMNS))
    stmt = (
        select(License)
        .where(License.deleted_at.is_(None))
        .options(selectinload(License.company), selectinload(License.provider))
        .order_by(License.software_name.asc())
    )
    for license in db.scalars(stmt):
        yield _csv_line([
            license.software_name,
            license.company.name if license.company else None,
            license.provider.name if license.provider else None,
            license.billing_cycle,
            license.license_model,
            license.seat_count,
            license.cost_per_user,
            license.total_cost,
            license.currency,
            license.renewal_date,
            license.status,
            license.notes,
        ])
