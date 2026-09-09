from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.models import Assignment, Location, Person
from app.schemas.people import PersonCreate, PersonRead, PersonUpdate
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor
from app.services.lookups import validate_references
from app.services.webhooks import emit

_LOAD_OPTIONS = (selectinload(Person.location),)


def _people_query(db: Session, filters: dict):
    """Build the filtered (unordered, unpaginated) Person select shared by
    list_people and the CSV export, so filter logic lives in exactly one place."""
    stmt = select(Person)
    q = filters.get("q")
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Person.full_name.ilike(like), Person.email.ilike(like)))
    if filters.get("contract_type"):
        stmt = stmt.where(Person.contract_type == filters["contract_type"])
    if filters.get("department"):
        stmt = stmt.where(Person.department == filters["department"])
    if filters.get("is_active") is not None:
        stmt = stmt.where(Person.is_active == filters["is_active"])
    return stmt


def list_people(
    db: Session,
    *,
    q: str | None = None,
    contract_type: str | None = None,
    department: str | None = None,
    is_active: bool | None = None,
    page: int = 1,
    per_page: int = 50,
) -> tuple[list[Person], int]:
    stmt = _people_query(
        db,
        {
            "q": q,
            "contract_type": contract_type,
            "department": department,
            "is_active": is_active,
        },
    )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    stmt = (
        stmt.options(*_LOAD_OPTIONS)
        .order_by(Person.full_name.asc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    return list(db.scalars(stmt).all()), total


def get_person(db: Session, person_id: int) -> Person:
    person = db.get(Person, person_id, options=_LOAD_OPTIONS)
    if person is None:
        problem(404, f"Person {person_id} not found.")
    return person


def _check_unique_email(db: Session, email: str, exclude_id: int | None = None) -> None:
    stmt = select(Person.id).where(Person.email == email)
    if exclude_id:
        stmt = stmt.where(Person.id != exclude_id)
    if db.scalar(stmt) is not None:
        problem(409, f"A person with email {email!r} already exists.")


def assigned_counts(db: Session, person_ids: list[int] | None = None) -> dict[int, int]:
    """Open (unreturned) assignment count per person, in one grouped query.

    ``person_ids`` scopes the grouping to one page's rows (people list page);
    ``None`` counts everyone (CSV export). Shared by both call sites.
    """
    stmt = select(Assignment.person_id, func.count(Assignment.id)).where(
        Assignment.returned_at.is_(None)
    )
    if person_ids is not None:
        if not person_ids:
            return {}
        stmt = stmt.where(Assignment.person_id.in_(person_ids))
    return dict(db.execute(stmt.group_by(Assignment.person_id)).all())


def create_person(db: Session, payload: PersonCreate, actor: Actor) -> Person:
    data = payload.model_dump()
    validate_references(db, data, location_id=Location)
    # Emails are stored lowercased everywhere (here, imports, sync) so lookups
    # can compare == on the raw column instead of an unindexable lower(email).
    data["email"] = data["email"].lower()
    _check_unique_email(db, data["email"])
    person = Person(**data)
    db.add(person)
    db.flush()
    write_audit(db, actor, "create", "person", person.id, build_diff({}, data))
    db.commit()
    person = get_person(db, person.id)
    emit("person.created", PersonRead.from_model(person).model_dump(mode="json"))
    return person


def update_person(db: Session, person_id: int, payload: PersonUpdate, actor: Actor) -> Person:
    person = get_person(db, person_id)
    data = payload.model_dump(exclude_unset=True)
    validate_references(db, data, location_id=Location)
    if "email" in data:
        data["email"] = data["email"].lower()  # emails are stored lowercased
        _check_unique_email(db, data["email"], exclude_id=person.id)
    before = {key: getattr(person, key) for key in data}
    for key, value in data.items():
        setattr(person, key, value)
    diff = build_diff(before, data)
    if diff["after"]:
        write_audit(db, actor, "update", "person", person.id, diff)
    db.commit()
    return get_person(db, person.id)


def _has_assignments(db: Session, person_id: int) -> bool:
    return (
        db.scalar(select(Assignment.id).where(Assignment.person_id == person_id).limit(1))
        is not None
    )


def delete_person(db: Session, person_id: int, actor: Actor) -> bool:
    """Delete a person; people with assignment history are deactivated instead.

    Returns True when the person was deactivated rather than deleted.
    """
    person = get_person(db, person_id)
    if _has_assignments(db, person_id):
        if person.is_active:
            person.is_active = False
            write_audit(
                db, actor, "update", "person", person.id,
                build_diff({"is_active": True}, {"is_active": False}),
            )
            db.commit()
        return True
    write_audit(
        db, actor, "delete", "person", person.id,
        build_diff({"full_name": person.full_name, "email": person.email}, {}),
    )
    db.delete(person)
    db.commit()
    return False


def hard_delete_person(db: Session, person_id: int, actor: Actor) -> None:
    person = get_person(db, person_id)
    if _has_assignments(db, person_id):
        problem(409, f"Person {person.full_name!r} has assignment history and cannot be deleted.")
    write_audit(
        db, actor, "delete", "person", person.id,
        build_diff({"full_name": person.full_name, "email": person.email}, {}),
    )
    db.delete(person)
    db.commit()
