from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import problem
from app.models import Asset, Category, Company, License, Location, Person, Vendor
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

LookupModel = type[Category] | type[Location] | type[Vendor] | type[Company]

ENTITY_TYPES: dict[type, str] = {
    Category: "category",
    Location: "location",
    Vendor: "vendor",
    Company: "company",
}

_REFERENCES: dict[type, tuple] = {
    Category: ((Asset, Asset.category_id),),
    Location: ((Asset, Asset.location_id), (Person, Person.location_id)),
    Vendor: ((Asset, Asset.vendor_id), (License, License.provider_id)),
    Company: ((Asset, Asset.company_id), (License, License.company_id)),
}


def list_items(db: Session, model: LookupModel) -> list:
    return list(db.scalars(select(model).order_by(model.name.asc())).all())


def get_item(db: Session, model: LookupModel, item_id: int):
    item = db.get(model, item_id)
    if item is None:
        problem(404, f"{ENTITY_TYPES[model].capitalize()} {item_id} not found.")
    return item


def _check_unique_name(db: Session, model: LookupModel, name: str, exclude_id: int | None = None):
    stmt = select(model.id).where(model.name == name)
    if exclude_id:
        stmt = stmt.where(model.id != exclude_id)
    if db.scalar(stmt) is not None:
        problem(409, f"A {ENTITY_TYPES[model]} named {name!r} already exists.")


def create_item(db: Session, model: LookupModel, data: dict, actor: Actor):
    _check_unique_name(db, model, data["name"])
    item = model(**data)
    db.add(item)
    db.flush()
    write_audit(db, actor, "create", ENTITY_TYPES[model], item.id, build_diff({}, data))
    db.commit()
    return item


def update_item(db: Session, model: LookupModel, item_id: int, data: dict, actor: Actor):
    item = get_item(db, model, item_id)
    if "name" in data:
        _check_unique_name(db, model, data["name"], exclude_id=item.id)
    before = {key: getattr(item, key) for key in data}
    for key, value in data.items():
        setattr(item, key, value)
    diff = build_diff(before, data)
    if diff["after"]:
        write_audit(db, actor, "update", ENTITY_TYPES[model], item.id, diff)
    db.commit()
    return item


def delete_item(db: Session, model: LookupModel, item_id: int, actor: Actor) -> None:
    item = get_item(db, model, item_id)
    for ref_model, ref_column in _REFERENCES[model]:
        if db.scalar(select(ref_model.id).where(ref_column == item.id).limit(1)) is not None:
            problem(
                409,
                f"{ENTITY_TYPES[model].capitalize()} {item.name!r} is referenced by existing "
                f"{ref_model.__tablename__} rows and cannot be deleted.",
            )
    write_audit(
        db, actor, "delete", ENTITY_TYPES[model], item.id, build_diff({"name": item.name}, {})
    )
    db.delete(item)
    db.commit()
