"""CSV imports: parse + validate whole files, then bulk-create in one transaction."""

import csv
import io
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import CONTRACT_TYPE_LABELS, CONTRACT_TYPES
from app.errors import problem
from app.models import Asset, Category, Company, License, Location, Person, Vendor
from app.schemas.assets import AssetCreate
from app.schemas.licenses import LicenseCreate
from app.schemas.people import PersonCreate
from app.services.assets import next_asset_tag
from app.services.audit import write_audit
from app.services.auth import Actor
from app.services.licenses import _computed_total
from app.services.webhooks import emit

MAX_ROWS = 5000

# contract_type accepts enum values ("full_time") and UI labels ("Full Time"),
# both case-insensitively.
_CONTRACT_TYPE_ALIASES = {value.lower(): value for value in CONTRACT_TYPES} | {
    label.lower(): value for value, label in CONTRACT_TYPE_LABELS.items()
}


@dataclass(frozen=True)
class ImportSpec:
    audit_entity: str  # singular entity_type used in the audit log
    schema: type[BaseModel]
    columns: tuple[str, ...]
    example: tuple[str, ...]
    # csv column -> (lookup model, foreign-key field on the schema)
    lookups: dict[str, tuple[type, str]] = field(default_factory=dict)


SPECS: dict[str, ImportSpec] = {
    "assets": ImportSpec(
        audit_entity="asset",
        schema=AssetCreate,
        columns=(
            "asset_tag", "name", "category", "status", "condition", "brand", "model",
            "serial_number", "company", "location", "vendor", "purchase_date", "cost",
            "currency", "warranty_expires", "end_of_life_date", "notes",
        ),
        example=(
            "", "MacBook Pro 14", "Laptop", "in_stock", "good", "Apple", "A2779",
            "C02XL0GHJGH5", "", "", "", "2026-01-15", "1999.00", "USD", "2029-01-15",
            "", "Left asset_tag empty to auto-generate a tag.",
        ),
        lookups={
            "category": (Category, "category_id"),
            "company": (Company, "company_id"),
            "location": (Location, "location_id"),
            "vendor": (Vendor, "vendor_id"),
        },
    ),
    "people": ImportSpec(
        audit_entity="person",
        schema=PersonCreate,
        columns=(
            "full_name", "email", "contract_type", "department", "title", "location", "notes",
        ),
        example=(
            "Ada Lovelace", "ada.lovelace@example.com", "Full Time", "Engineering",
            "Software Engineer", "", "",
        ),
        lookups={"location": (Location, "location_id")},
    ),
    "licenses": ImportSpec(
        audit_entity="license",
        schema=LicenseCreate,
        columns=(
            "software_name", "company", "provider", "billing_cycle", "license_model",
            "seat_count", "cost_per_user", "total_cost", "currency", "renewal_date",
            "status", "notes",
        ),
        example=(
            "Slack", "", "", "yearly", "per_user", "25", "8.75", "", "USD",
            "2027-01-01", "active", "",
        ),
        lookups={"company": (Company, "company_id"), "provider": (Vendor, "provider_id")},
    ),
}


def get_spec(entity: str) -> ImportSpec:
    spec = SPECS.get(entity)
    if spec is None:
        problem(404, f"Unknown import entity {entity!r}. Expected one of: {', '.join(SPECS)}.")
    return spec


def _build_lookup_maps(db: Session, spec: ImportSpec) -> dict[str, dict[str, int]]:
    """One ``SELECT id, name`` per lookup table: column -> lowercased name -> id.

    Replaces the old per-cell ``_resolve_lookup`` SELECTs — a max-size asset
    file with four lookup columns used to cost up to 20,000 queries; this is 4.
    """
    maps: dict[str, dict[str, int]] = {}
    for column, (model, _fk_field) in spec.lookups.items():
        maps[column] = {
            name.lower(): item_id for item_id, name in db.execute(select(model.id, model.name))
        }
    return maps


def _build_duplicate_sets(db: Session, entity: str) -> dict[str, set]:
    """Existing asset_tag/serial_number/email values as sets (one query each).

    Replaces the per-row duplicate SELECTs — up to 10,000 more queries on a
    max-size file. Lowercased where the column is matched case-insensitively.
    """
    sets: dict[str, set] = {}
    if entity in ("assets", "people"):
        sets["asset_tag"] = {
            tag for (tag,) in db.execute(select(Asset.asset_tag).where(Asset.asset_tag.is_not(None)))
        }
        sets["serial_number"] = {
            serial
            for (serial,) in db.execute(
                select(Asset.serial_number).where(Asset.serial_number.is_not(None))
            )
        }
    if entity == "people":
        sets["email"] = {
            (email or "").lower() for (email,) in db.execute(select(Person.email))
        }
    return sets


def template_csv(entity: str) -> str:
    """Header row plus one realistic, importable example row."""
    spec = get_spec(entity)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(spec.columns)
    writer.writerow(spec.example)
    return buffer.getvalue()


def _read_rows(file_bytes: bytes) -> tuple[list[str], list[list[str]]]:
    settings = get_settings()
    if len(file_bytes) > settings.max_upload_mb * 1024 * 1024:
        problem(413, f"File exceeds the {settings.max_upload_mb} MB upload limit.")
    try:
        text = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        problem(422, "File is not valid UTF-8 text; export/save it as a UTF-8 CSV.")
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None or not any(cell.strip() for cell in header):
        problem(422, "CSV file is empty; the first row must be the column header.")
    rows = list(reader)
    if len(rows) > MAX_ROWS:
        problem(422, f"CSV has {len(rows)} data rows; the limit is {MAX_ROWS} per file.")
    return [cell.strip().lower() for cell in header], rows


def _row_error(row: int, field_name: str, message: str) -> dict:
    return {"row": row, "field": field_name, "message": message}


def _check_asset_duplicates(
    existing: dict[str, set], payload: AssetCreate, row: int, seen: dict
) -> list[dict]:
    errors = []
    if payload.asset_tag:
        if payload.asset_tag in existing["asset_tag"]:
            errors.append(
                _row_error(row, "asset_tag", f"Asset tag {payload.asset_tag!r} is already in use.")
            )
        elif payload.asset_tag in seen["asset_tag"]:
            errors.append(
                _row_error(
                    row, "asset_tag",
                    f"Asset tag {payload.asset_tag!r} appears more than once in the file.",
                )
            )
        seen["asset_tag"].add(payload.asset_tag)
    if payload.serial_number:
        if payload.serial_number in existing["serial_number"]:
            errors.append(
                _row_error(
                    row, "serial_number",
                    f"Serial number {payload.serial_number!r} is already in use.",
                )
            )
        elif payload.serial_number in seen["serial_number"]:
            errors.append(
                _row_error(
                    row, "serial_number",
                    f"Serial number {payload.serial_number!r} appears more than once in the file.",
                )
            )
        seen["serial_number"].add(payload.serial_number)
    return errors


def _check_person_duplicates(
    existing: dict[str, set], payload: PersonCreate, row: int, seen: dict
) -> list[dict]:
    errors = []
    email = payload.email.lower()
    if email in existing["email"]:
        errors.append(
            _row_error(row, "email", f"A person with email {payload.email!r} already exists.")
        )
    elif email in seen["email"]:
        errors.append(
            _row_error(row, "email", f"Email {payload.email!r} appears more than once in the file.")
        )
    seen["email"].add(email)
    return errors


def parse_and_validate(
    db: Session, entity: str, file_bytes: bytes
) -> tuple[list[BaseModel], list[dict]]:
    """Parse a CSV upload into validated Create payloads.

    Returns ``(rows, errors)`` where errors are ``{row, field, message}`` dicts with
    1-based data-row numbers (the header is row 0). ``rows`` only contains payloads
    for rows without errors; nothing may be imported unless ``errors`` is empty.
    """
    spec = get_spec(entity)
    header, raw_rows = _read_rows(file_bytes)
    known = set(spec.columns)

    # Preload everything the per-row pass used to query for (see the builders).
    lookup_maps = _build_lookup_maps(db, spec)
    existing = _build_duplicate_sets(db, entity)

    payloads: list[BaseModel] = []
    errors: list[dict] = []
    seen: dict[str, set] = {"asset_tag": set(), "serial_number": set(), "email": set()}

    for row_number, raw in enumerate(raw_rows, start=1):
        cells = {
            column: raw[index].strip() if index < len(raw) else ""
            for index, column in enumerate(header)
            if column in known
        }
        if not any(cell.strip() for cell in raw):
            continue  # ignore fully blank lines
        row_errors: list[dict] = []
        data: dict = {}
        failed_lookups: set[str] = set()  # fk fields already reported as unknown names
        for column, value in cells.items():
            if value == "":
                continue  # empty optional cells -> schema default / NULL
            if column in spec.lookups:
                _model, fk_field = spec.lookups[column]
                item_id = lookup_maps[column].get(value.lower())
                if item_id is None:
                    row_errors.append(
                        _row_error(row_number, column, f"Unknown {column} {value!r}.")
                    )
                    failed_lookups.add(fk_field)
                else:
                    data[fk_field] = item_id
            elif column == "contract_type":
                data[column] = _CONTRACT_TYPE_ALIASES.get(value.lower(), value)
            else:
                data[column] = value

        payload: BaseModel | None = None
        try:
            payload = spec.schema(**data)
        except ValidationError as exc:
            for err in exc.errors():
                field_name = str(err["loc"][0]) if err["loc"] else "__all__"
                if field_name in failed_lookups:
                    continue  # the unknown-name error already covers this field
                row_errors.append(_row_error(row_number, field_name, err["msg"]))

        if payload is not None:
            if entity == "assets":
                row_errors.extend(_check_asset_duplicates(existing, payload, row_number, seen))
            elif entity == "people":
                row_errors.extend(_check_person_duplicates(existing, payload, row_number, seen))

        if row_errors:
            errors.extend(row_errors)
        elif payload is not None:
            payloads.append(payload)

    return payloads, errors


def _build_asset(db: Session, payload: BaseModel) -> Asset:
    data = payload.model_dump()
    if not data.get("asset_tag"):
        data["asset_tag"] = next_asset_tag(db)
    return Asset(**data)


def _build_person(db: Session, payload: BaseModel) -> Person:
    data = payload.model_dump()
    data["email"] = data["email"].lower()  # emails are stored lowercased
    return Person(**data)


def _build_license(db: Session, payload: BaseModel) -> License:
    data = payload.model_dump()
    if data.get("total_cost") is None:
        data["total_cost"] = _computed_total(data)
    return License(**data)


_BUILDERS = {"assets": _build_asset, "people": _build_person, "licenses": _build_license}


def import_rows(db: Session, entity: str, rows: list[BaseModel], actor: Actor) -> int:
    """All-or-nothing bulk create; one audit entry with the created count."""
    spec = get_spec(entity)
    builder = _BUILDERS[entity]
    try:
        for payload in rows:
            db.add(builder(db, payload))
            # Flush per row so auto asset tags see rows created earlier in this import.
            db.flush()
        write_audit(db, actor, "import", spec.audit_entity, None, {"created": len(rows)})
        db.commit()
    except Exception:
        db.rollback()
        raise
    emit("import.completed", {"entity": entity, "created": len(rows)})
    return len(rows)
