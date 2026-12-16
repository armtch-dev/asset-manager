from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Assignment, Location
from app.schemas.people import PersonCreate, PersonUpdate
from app.services import lookups
from app.services import people as service
from app.services.assets import list_assets
from app.services.export import PERSON_TABLE_COLUMNS, default_visibility
from app.services.recovery import list_recovery
from app.web import templates
from app.web.deps import DbSession, WebAdmin, WebUser, actor_for
from app.web.forms import ParsedForm, form_to_dict, validate

router = APIRouter(prefix="/people")

PER_PAGE = 25

_FORM_FIELDS = (
    "full_name", "email", "contract_type", "department", "title", "location_id", "notes",
)

#: Column catalog for the people table — see the twin in app/web/assets.py.
_COLUMN_CONTEXT = {
    "columns": PERSON_TABLE_COLUMNS,
    "column_defaults": default_visibility(PERSON_TABLE_COLUMNS),
}


@router.get("")
def people_list(
    request: Request,
    db: DbSession,
    user: WebUser,
    q: str = "",
    contract_type: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    items, total = service.list_people(
        db, q=q or None, contract_type=contract_type or None, page=page, per_page=PER_PAGE
    )
    counts = service.assigned_counts(db, [person.id for person in items])
    context = {
        "user": user,
        "active_nav": "people",
        "people": items,
        "assigned_counts": counts,
        "total": total,
        "page": page,
        "per_page": PER_PAGE,
        "q": q,
        "contract_type": contract_type,
        "base_qs": urlencode({k: v for k, v in {"q": q, "contract_type": contract_type}.items()
                              if v}),
        **_COLUMN_CONTEXT,
    }
    partial = request.headers.get("HX-Request")
    query = "&".join(filter(None, (context["base_qs"], f"page={page}")))
    return templates.TemplateResponse(
        request, "partials/people_table.html" if partial else "people_list.html", context,
        headers={"HX-Push-Url": f"/people?{query}"} if partial else {},
    )


def _form_page(
    request: Request,
    db: DbSession,
    user,
    *,
    person=None,
    values: dict | None = None,
    errors: dict | None = None,
    status_code: int = 200,
) -> Response:
    if values is None:
        values = (
            {field: getattr(person, field) for field in _FORM_FIELDS}
            if person is not None
            else {}
        )
        if person is not None:
            values["is_active"] = person.is_active
    return templates.TemplateResponse(
        request,
        "person_form.html",
        {
            "user": user,
            "active_nav": "people",
            "person": person,
            "values": values,
            "errors": errors or {},
            "locations": lookups.list_items(db, Location),
        },
        status_code=status_code,
    )


@router.get("/new")
def person_new(request: Request, db: DbSession, user: WebAdmin) -> Response:
    return _form_page(request, db, user)


@router.post("/new")
def person_create(request: Request, db: DbSession, user: WebAdmin, form: ParsedForm) -> Response:
    data = form_to_dict(form, drop_empty=True)
    payload, errors = validate(PersonCreate, data)
    if payload is None:
        return _form_page(request, db, user, values=data, errors=errors, status_code=422)
    try:
        person = service.create_person(db, payload, actor_for(user))
    except HTTPException as exc:
        return _form_page(request, db, user, values=data,
                          errors={"__all__": str(exc.detail)}, status_code=exc.status_code)
    return RedirectResponse(f"/people/{person.id}", status_code=303)


@router.get("/recovery")
def equipment_recovery(
    request: Request, db: DbSession, user: WebAdmin, page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    holders, total = list_recovery(db, page=page, per_page=PER_PAGE)
    partial = request.headers.get("HX-Request")
    return templates.TemplateResponse(
        request,
        "recovery.html",
        {
            "user": user, "active_nav": "people", "partial": partial,
            "holders": holders, "total": total, "page": page, "per_page": PER_PAGE,
        },
        headers={"HX-Push-Url": f"/people/recovery?page={page}"} if partial else {},
    )

@router.get("/{person_id}")
def person_detail(request: Request, db: DbSession, user: WebUser, person_id: int) -> Response:
    person = service.get_person(db, person_id)
    current_assets, _ = list_assets(db, assigned_to=person.id, per_page=200)
    past_assignments = list(
        db.scalars(
            select(Assignment)
            .options(selectinload(Assignment.asset))  # template reads a.asset per row
            .where(Assignment.person_id == person.id, Assignment.returned_at.is_not(None))
            .order_by(Assignment.returned_at.desc())
            .limit(50)
        ).all()
    )
    return templates.TemplateResponse(
        request,
        "person_detail.html",
        {
            "user": user,
            "active_nav": "people",
            "person": person,
            "current_assets": current_assets,
            "past_assignments": past_assignments,
        },
    )


@router.get("/{person_id}/edit")
def person_edit(request: Request, db: DbSession, user: WebAdmin, person_id: int) -> Response:
    person = service.get_person(db, person_id)
    return _form_page(request, db, user, person=person)


@router.post("/{person_id}/edit")
def person_update(
    request: Request, db: DbSession, user: WebAdmin, person_id: int, form: ParsedForm
) -> Response:
    person = service.get_person(db, person_id)
    data = form_to_dict(form, drop_empty=False, checkboxes=("is_active",))
    payload, errors = validate(PersonUpdate, data)
    if payload is None:
        return _form_page(request, db, user, person=person, values=data, errors=errors,
                          status_code=422)
    try:
        service.update_person(db, person_id, payload, actor_for(user))
    except HTTPException as exc:
        return _form_page(request, db, user, person=person, values=data,
                          errors={"__all__": str(exc.detail)}, status_code=exc.status_code)
    return RedirectResponse(f"/people/{person_id}", status_code=303)


@router.post("/{person_id}/delete")
def person_delete(request: Request, db: DbSession, user: WebAdmin, person_id: int) -> Response:
    service.delete_person(db, person_id, actor_for(user))
    return RedirectResponse("/people", status_code=303)
