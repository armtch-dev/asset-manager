from typing import Annotated

from fastapi import APIRouter, Form, Query, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import Response
from sqlalchemy import select

from app.errors import problem
from app.models import ApiToken, Category, Company, Location, User, Vendor
from app.services import lookups as lookup_service
from app.services.audit import build_diff, list_audit, write_audit
from app.services.auth import create_api_token, hash_password
from app.web import templates
from app.web.deps import DbSession, WebAdmin, WebUser, actor_for

router = APIRouter(prefix="/settings")

LOOKUP_KINDS: dict[str, dict] = {
    "categories": {"model": Category, "label": "Categories", "singular": "category",
                   "fields": ("name",), "checkboxes": ("is_computer",)},
    "locations": {"model": Location, "label": "Locations", "singular": "location",
                  "fields": ("name",), "checkboxes": ()},
    "vendors": {"model": Vendor, "label": "Vendors", "singular": "vendor",
                "fields": ("name", "contact", "url"), "checkboxes": ()},
    "companies": {"model": Company, "label": "Companies", "singular": "company",
                  "fields": ("name", "notes"), "checkboxes": ()},
}
TABS = (*LOOKUP_KINDS, "users", "tokens", "audit")
ADMIN_TABS = ("users", "tokens")
AUDIT_ENTITY_TYPES = (
    "asset", "license", "person", "category", "location", "vendor", "company",
    "attachment", "integration", "api_token", "user",
)
AUDIT_PER_PAGE = 25


def _tab_context(db: DbSession, user, tab: str, **extra) -> dict:
    context: dict = {"user": user, "tab": tab, "tabs": TABS, "admin_tabs": ADMIN_TABS, **extra}
    if tab in LOOKUP_KINDS:
        meta = LOOKUP_KINDS[tab]
        context.update(
            kind=tab, meta=meta, items=lookup_service.list_items(db, meta["model"])
        )
    elif tab == "users":
        context["users"] = list(db.scalars(select(User).order_by(User.email.asc())).all())
    elif tab == "tokens":
        context["tokens"] = list(db.scalars(select(ApiToken).order_by(ApiToken.id.asc())).all())
    elif tab == "audit":
        entity_type = extra.get("entity_type", "")
        page = extra.get("page", 1)
        entries, total = list_audit(db, entity_type=entity_type or None, page=page,
                                    per_page=AUDIT_PER_PAGE)
        context.update(entries=entries, total=total, page=page, per_page=AUDIT_PER_PAGE,
                       entity_type=entity_type, entity_types=AUDIT_ENTITY_TYPES)
    return context


def _guard_tab(tab: str, user) -> str:
    if tab not in TABS:
        tab = "categories"
    if tab in ADMIN_TABS and user.role != "admin":
        problem(403, "Admin role required for this page.")
    return tab


def _tab_template(tab: str) -> str:
    if tab in LOOKUP_KINDS:
        return "partials/settings_tab_lookups.html"
    return f"partials/settings_tab_{tab}.html"


@router.get("")
def settings_page(
    request: Request,
    db: DbSession,
    user: WebUser,
    tab: str = "categories",
    entity_type: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    tab = _guard_tab(tab, user)
    context = _tab_context(db, user, tab, entity_type=entity_type, page=page)
    context.update(active_nav="settings", tab_template=_tab_template(tab))
    return templates.TemplateResponse(request, "settings.html", context)


@router.get("/tabs/{tab}")
def settings_tab(
    request: Request,
    db: DbSession,
    user: WebUser,
    tab: str,
    entity_type: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    tab = _guard_tab(tab, user)
    context = _tab_context(db, user, tab, entity_type=entity_type, page=page)
    return templates.TemplateResponse(request, _tab_template(tab), context)


# --- Lookup management -----------------------------------------------------------


def _lookup_form_data(form, meta: dict) -> dict:
    data = {}
    for field in meta["fields"]:
        value = str(form.get(field, "")).strip()
        data[field] = value or None
    for box in meta["checkboxes"]:
        data[box] = box in form
    return data


def _lookup_response(
    request: Request, db: DbSession, user, kind: str, *, error: str | None = None,
    status_code: int = 200,
) -> Response:
    context = _tab_context(db, user, kind, error=error)
    return templates.TemplateResponse(
        request, "partials/settings_tab_lookups.html", context, status_code=status_code
    )


@router.post("/lookups/{kind}")
async def lookup_create(request: Request, db: DbSession, user: WebAdmin, kind: str) -> Response:
    meta = LOOKUP_KINDS.get(kind)
    if meta is None:
        problem(404, f"Unknown settings section {kind!r}.")
    form = await request.form()
    data = _lookup_form_data(form, meta)
    if not data.get("name"):
        return _lookup_response(request, db, user, kind, error="Name is required.",
                                status_code=422)
    try:
        lookup_service.create_item(db, meta["model"], data, actor_for(user))
    except HTTPException as exc:
        return _lookup_response(request, db, user, kind, error=str(exc.detail),
                                status_code=exc.status_code)
    return _lookup_response(request, db, user, kind)


@router.post("/lookups/{kind}/{item_id}/edit")
async def lookup_update(
    request: Request, db: DbSession, user: WebAdmin, kind: str, item_id: int
) -> Response:
    meta = LOOKUP_KINDS.get(kind)
    if meta is None:
        problem(404, f"Unknown settings section {kind!r}.")
    form = await request.form()
    data = _lookup_form_data(form, meta)
    if not data.get("name"):
        return _lookup_response(request, db, user, kind, error="Name is required.",
                                status_code=422)
    try:
        lookup_service.update_item(db, meta["model"], item_id, data, actor_for(user))
    except HTTPException as exc:
        return _lookup_response(request, db, user, kind, error=str(exc.detail),
                                status_code=exc.status_code)
    return _lookup_response(request, db, user, kind)


@router.post("/lookups/{kind}/{item_id}/delete")
def lookup_delete(
    request: Request, db: DbSession, user: WebAdmin, kind: str, item_id: int
) -> Response:
    meta = LOOKUP_KINDS.get(kind)
    if meta is None:
        problem(404, f"Unknown settings section {kind!r}.")
    try:
        lookup_service.delete_item(db, meta["model"], item_id, actor_for(user))
    except HTTPException as exc:
        return _lookup_response(request, db, user, kind, error=str(exc.detail),
                                status_code=exc.status_code)
    return _lookup_response(request, db, user, kind)


# --- App users -------------------------------------------------------------------


def _users_response(
    request: Request, db: DbSession, user, *, error: str | None = None, status_code: int = 200
) -> Response:
    context = _tab_context(db, user, "users", error=error)
    return templates.TemplateResponse(
        request, "partials/settings_tab_users.html", context, status_code=status_code
    )


@router.post("/users")
def user_create(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "viewer",
) -> Response:
    email = email.strip().lower()
    if not email or "@" not in email:
        return _users_response(request, db, user, error="Enter a valid email address.",
                               status_code=422)
    if len(password) < 8:
        return _users_response(request, db, user,
                               error="Password must be at least 8 characters.", status_code=422)
    if role not in ("admin", "viewer"):
        role = "viewer"
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        return _users_response(request, db, user,
                               error=f"A user with email {email!r} already exists.",
                               status_code=409)
    new_user = User(email=email, password_hash=hash_password(password), role=role)
    db.add(new_user)
    db.flush()
    write_audit(db, actor_for(user), "create", "user", new_user.id,
                build_diff({}, {"email": email, "role": role}))
    db.commit()
    return _users_response(request, db, user)


# --- API tokens ------------------------------------------------------------------


def _tokens_response(
    request: Request, db: DbSession, user, *, error: str | None = None,
    new_token: str | None = None, new_token_name: str | None = None, status_code: int = 200,
) -> Response:
    context = _tab_context(db, user, "tokens", error=error, new_token=new_token,
                           new_token_name=new_token_name)
    return templates.TemplateResponse(
        request, "partials/settings_tab_tokens.html", context, status_code=status_code
    )


@router.post("/tokens")
def token_create(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    name: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "viewer",
) -> Response:
    name = name.strip()
    if not name:
        return _tokens_response(request, db, user, error="Token name is required.",
                                status_code=422)
    if role not in ("admin", "viewer"):
        role = "viewer"
    try:
        token, plaintext = create_api_token(db, name, role, None)
    except HTTPException as exc:
        return _tokens_response(request, db, user, error=str(exc.detail),
                                status_code=exc.status_code)
    write_audit(db, actor_for(user), "create", "api_token", token.id,
                build_diff({}, {"name": token.name, "role": token.role}))
    db.commit()
    return _tokens_response(request, db, user, new_token=plaintext, new_token_name=name)


@router.post("/tokens/{token_id}/revoke")
def token_revoke(request: Request, db: DbSession, user: WebAdmin, token_id: int) -> Response:
    token = db.get(ApiToken, token_id)
    if token is None:
        return _tokens_response(request, db, user, error=f"API token {token_id} not found.",
                                status_code=404)
    write_audit(db, actor_for(user), "delete", "api_token", token.id,
                build_diff({"name": token.name}, {}))
    db.delete(token)
    db.commit()
    return _tokens_response(request, db, user)
