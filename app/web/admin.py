"""Admin portal: users, API tokens, lookups, and the audit-log viewer.

Every route here requires the admin role — viewers get the HTML 403 page
even on GETs. The old /settings URLs permanently redirect into /admin.
"""

from typing import Annotated

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app.config import get_settings
from app.errors import problem
from app.models import ApiToken, Category, Company, Location, User, Vendor
from app.schemas.webhooks import WebhookCreate, WebhookUpdate
from app.services import branding as branding_service
from app.services import lookups as lookup_service
from app.services import oauth as oauth_service
from app.services import reports as report_service
from app.services import webhooks as webhook_service
from app.services.audit import build_diff, entity_labels, list_audit, write_audit
from app.services.auth import create_api_token, hash_password, reset_totp
from app.web import templates
from app.web.deps import DbSession, WebAdmin, actor_for
from app.web.forms import ParsedForm

router = APIRouter(prefix="/admin")
redirect_router = APIRouter()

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
TABS = ("users", "tokens", "webhooks", "reports", "lookups", "branding", "audit")
AUDIT_ENTITY_TYPES = (
    "asset", "license", "person", "category", "location", "vendor", "company",
    "attachment", "integration", "api_token", "oauth_grant", "user", "webhook", "branding",
)
AUDIT_PER_PAGE = 25
REPORTS_PER_PAGE = 25
WEBHOOK_HISTORY_LIMIT = 20


@redirect_router.get("/settings")
def settings_redirect(tab: str = "") -> RedirectResponse:
    """The pre-admin-portal /settings URLs redirect permanently into /admin."""
    if tab in LOOKUP_KINDS:
        target = f"/admin?tab=lookups&kind={tab}"
    elif tab in TABS:
        target = f"/admin?tab={tab}"
    else:
        target = "/admin"
    return RedirectResponse(target, status_code=301)


def _normalize_kind(kind: str) -> str:
    return kind if kind in LOOKUP_KINDS else "categories"


def _tab_context(db: DbSession, user, tab: str, **extra) -> dict:
    context: dict = {"user": user, "tab": tab, "tabs": TABS, **extra}
    if tab == "lookups":
        kind = _normalize_kind(extra.get("kind", ""))
        meta = LOOKUP_KINDS[kind]
        context.update(kind=kind, meta=meta, kinds=LOOKUP_KINDS,
                       items=lookup_service.list_items(db, meta["model"]))
    elif tab == "users":
        context["users"] = list(db.scalars(select(User).order_by(User.email.asc())).all())
    elif tab == "tokens":
        # The tab carries two credential kinds: static API tokens, and the OAuth
        # grants ("Connected apps") that claude.ai / Claude Desktop connectors
        # get by signing in. Both are revoked from the same place.
        context["tokens"] = list(db.scalars(select(ApiToken).order_by(ApiToken.id.asc())).all())
        context["grants"] = oauth_service.list_grants(db)
        # Same "/mcp" literal as app/web/oauth.py — the constant in
        # app/mcp_server.py is not imported so the module stays unloaded
        # when MCP_ENABLED is off.
        settings = get_settings()
        context["mcp_enabled"] = settings.mcp_enabled
        context["mcp_url"] = f"{settings.mcp_origin}/mcp"
        context["mcp_warnings"] = settings.mcp_configuration_warnings()
    elif tab == "webhooks":
        webhooks = webhook_service.list_webhooks(db)
        context.update(
            webhooks=webhooks,
            events=webhook_service.EVENTS,
            # One batched query for all delivery histories (was W+1 per render).
            deliveries=webhook_service.deliveries_by_webhook(
                db, [webhook.id for webhook in webhooks], limit=WEBHOOK_HISTORY_LIMIT
            ),
        )
    elif tab == "branding":
        context.update(logo=branding_service.logo_info(),
                       max_logo_kb=branding_service.MAX_LOGO_KB)
    elif tab == "reports":
        page = extra.get("page", 1)
        reports, total = report_service.list_reports(db, page=page, per_page=REPORTS_PER_PAGE)
        context.update(reports=reports, total=total, page=page, per_page=REPORTS_PER_PAGE)
    elif tab == "audit":
        entity_type = extra.get("entity_type", "")
        page = extra.get("page", 1)
        entries, total = list_audit(db, entity_type=entity_type or None, page=page,
                                    per_page=AUDIT_PER_PAGE)
        context.update(entries=entries, total=total, page=page, per_page=AUDIT_PER_PAGE,
                       entity_type=entity_type, entity_types=AUDIT_ENTITY_TYPES,
                       entity_labels=entity_labels(db, entries))
    return context


def _tab_template(tab: str) -> str:
    return f"partials/admin_tab_{tab}.html"


@router.get("")
def admin_page(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    tab: str = "users",
    kind: str = "",
    entity_type: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    if tab not in TABS:
        tab = "users"
    context = _tab_context(db, user, tab, kind=kind, entity_type=entity_type, page=page)
    context.update(active_nav="admin", tab_template=_tab_template(tab))
    return templates.TemplateResponse(request, "admin.html", context)


@router.get("/tabs/{tab}")
def admin_tab(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    tab: str,
    kind: str = "",
    entity_type: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    if tab not in TABS:
        tab = "users"
    context = _tab_context(db, user, tab, kind=kind, entity_type=entity_type, page=page)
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
    context = _tab_context(db, user, "lookups", kind=kind, error=error)
    return templates.TemplateResponse(
        request, "partials/admin_tab_lookups.html", context, status_code=status_code
    )


@router.post("/lookups/{kind}")
def lookup_create(
    request: Request, db: DbSession, user: WebAdmin, kind: str, form: ParsedForm
) -> Response:
    meta = LOOKUP_KINDS.get(kind)
    if meta is None:
        problem(404, f"Unknown admin section {kind!r}.")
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
def lookup_update(
    request: Request, db: DbSession, user: WebAdmin, kind: str, item_id: int, form: ParsedForm
) -> Response:
    meta = LOOKUP_KINDS.get(kind)
    if meta is None:
        problem(404, f"Unknown admin section {kind!r}.")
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
        problem(404, f"Unknown admin section {kind!r}.")
    try:
        lookup_service.delete_item(db, meta["model"], item_id, actor_for(user))
    except HTTPException as exc:
        return _lookup_response(request, db, user, kind, error=str(exc.detail),
                                status_code=exc.status_code)
    return _lookup_response(request, db, user, kind)


# --- Branding (QR label logo) ----------------------------------------------------


def _branding_response(
    request: Request, db: DbSession, user, *, error: str | None = None,
    notice: str | None = None, status_code: int = 200,
) -> Response:
    context = _tab_context(db, user, "branding", error=error, notice=notice)
    return templates.TemplateResponse(
        request, "partials/admin_tab_branding.html", context, status_code=status_code
    )


@router.post("/branding/logo")
def branding_logo_upload(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    file: Annotated[UploadFile, File()],
) -> Response:
    """Replace the QR label centre logo. Validation lives in the service."""
    try:
        branding_service.save_logo(db, file, actor_for(user))
    except HTTPException as exc:
        return _branding_response(request, db, user, error=str(exc.detail),
                                  status_code=exc.status_code)
    return _branding_response(request, db, user, notice="Label logo saved.")


@router.post("/branding/logo/delete")
def branding_logo_delete(request: Request, db: DbSession, user: WebAdmin) -> Response:
    if not branding_service.delete_logo(db, actor_for(user)):
        return _branding_response(request, db, user, error="There is no label logo to remove.",
                                  status_code=404)
    return _branding_response(request, db, user,
                              notice="Label logo removed. Labels now print without a centre logo.")


# --- App users -------------------------------------------------------------------


def _users_response(
    request: Request, db: DbSession, user, *, error: str | None = None,
    notice: str | None = None, close_modal: bool = False, status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> Response:
    context = _tab_context(db, user, "users", error=error, notice=notice,
                           close_modal=close_modal)
    return templates.TemplateResponse(
        request, "partials/admin_tab_users.html", context, status_code=status_code,
        headers=headers,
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


@router.post("/users/{user_id}/role")
def user_change_role(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    user_id: int,
    role: Annotated[str, Form()] = "",
) -> Response:
    target = db.get(User, user_id)
    if target is None:
        return _users_response(request, db, user, error=f"User {user_id} not found.",
                               status_code=404)
    if role not in ("admin", "viewer"):
        return _users_response(request, db, user, error="Choose a valid role.",
                               status_code=422)
    if target.id == user.id:
        return _users_response(request, db, user,
                               error="You cannot change your own role.", status_code=409)
    if target.role != role:
        write_audit(db, actor_for(user), "update", "user", target.id,
                    build_diff({"role": target.role}, {"role": role}))
        target.role = role
        db.commit()
    return _users_response(request, db, user,
                           notice=f"{target.email} is now {'an admin' if role == 'admin' else 'a viewer'}.")


@router.post("/users/{user_id}/deactivate")
def user_deactivate(request: Request, db: DbSession, user: WebAdmin, user_id: int) -> Response:
    target = db.get(User, user_id)
    if target is None:
        return _users_response(request, db, user, error=f"User {user_id} not found.",
                               status_code=404)
    if target.id == user.id:
        return _users_response(request, db, user,
                               error="You cannot deactivate your own account.", status_code=409)
    if target.is_active:
        write_audit(db, actor_for(user), "update", "user", target.id,
                    build_diff({"is_active": True}, {"is_active": False}))
        target.is_active = False
        db.commit()
    return _users_response(request, db, user, notice=f"{target.email} deactivated.")


@router.post("/users/{user_id}/reactivate")
def user_reactivate(request: Request, db: DbSession, user: WebAdmin, user_id: int) -> Response:
    target = db.get(User, user_id)
    if target is None:
        return _users_response(request, db, user, error=f"User {user_id} not found.",
                               status_code=404)
    if not target.is_active:
        write_audit(db, actor_for(user), "update", "user", target.id,
                    build_diff({"is_active": False}, {"is_active": True}))
        target.is_active = True
        db.commit()
    return _users_response(request, db, user, notice=f"{target.email} reactivated.")


@router.post("/users/{user_id}/reset-2fa")
def user_reset_2fa(request: Request, db: DbSession, user: WebAdmin, user_id: int) -> Response:
    target = db.get(User, user_id)
    if target is None:
        return _users_response(request, db, user, error=f"User {user_id} not found.",
                               status_code=404)
    reset_totp(db, target, actor_for(user))
    return _users_response(request, db, user, notice=f"2FA reset for {target.email}.")


@router.get("/users/{user_id}/password")
def user_password_form(request: Request, db: DbSession, user: WebAdmin, user_id: int) -> Response:
    target = db.get(User, user_id)
    if target is None:
        problem(404, f"User {user_id} not found.")
    return templates.TemplateResponse(
        request, "partials/admin_user_password_modal.html", {"user": user, "target": target}
    )


@router.post("/users/{user_id}/password")
def user_password_set(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    user_id: int,
    password: Annotated[str, Form()] = "",
) -> Response:
    target = db.get(User, user_id)
    if target is None:
        problem(404, f"User {user_id} not found.")
    if len(password) < 8:
        return templates.TemplateResponse(
            request, "partials/admin_user_password_modal.html",
            {"user": user, "target": target,
             "error": "Password must be at least 8 characters."},
            status_code=422,
        )
    target.password_hash = hash_password(password)
    write_audit(db, actor_for(user), "update", "user", target.id,
                build_diff({}, {"password_set": True}))
    db.commit()
    # The modal form targets #modal; retarget the fresh users tab into the panel
    # and clear the modal via the out-of-band swap in the partial.
    return _users_response(
        request, db, user, close_modal=True,
        notice=f"Password for {target.email} updated.",
        headers={"HX-Retarget": "#admin-panel", "HX-Reswap": "innerHTML"},
    )


# --- Webhooks --------------------------------------------------------------------


def _webhooks_response(
    request: Request, db: DbSession, user, *, error: str | None = None,
    notice: str | None = None, close_modal: bool = False, status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> Response:
    context = _tab_context(db, user, "webhooks", error=error, notice=notice,
                           close_modal=close_modal)
    return templates.TemplateResponse(
        request, "partials/admin_tab_webhooks.html", context, status_code=status_code,
        headers=headers,
    )


def _webhook_modal(
    request: Request, db: DbSession, user, *, webhook=None, values: dict | None = None,
    error: str | None = None, status_code: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "partials/admin_webhook_modal.html",
        {
            "user": user,
            "webhook": webhook,
            "values": values or {},
            "events": webhook_service.EVENTS,
            "masked_secret": webhook_service.masked_secret(webhook) if webhook else None,
            "error": error,
        },
        status_code=status_code,
    )


def _webhook_form(form) -> tuple[dict, list[str]]:
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    events = [str(event) for event in form.getlist("events")]
    values["__events"] = events  # keeps checkboxes ticked on validation-error re-render
    return values, events


def _webhook_saved_response(request: Request, db: DbSession, user, notice: str) -> Response:
    # The modal form targets #modal; retarget the fresh webhooks tab into the
    # panel and clear the modal via the out-of-band swap in the partial.
    return _webhooks_response(
        request, db, user, close_modal=True, notice=notice,
        headers={"HX-Retarget": "#admin-panel", "HX-Reswap": "innerHTML"},
    )


@router.get("/webhooks/new")
def webhook_new(request: Request, db: DbSession, user: WebAdmin) -> Response:
    return _webhook_modal(request, db, user)


@router.post("/webhooks")
def webhook_create(request: Request, db: DbSession, user: WebAdmin, form: ParsedForm) -> Response:
    values, events = _webhook_form(form)
    try:
        payload = WebhookCreate(
            name=str(form.get("name", "")).strip(),
            url=str(form.get("url", "")).strip(),
            secret=str(form.get("secret", "")).strip() or None,
            events=events,
            enabled="enabled" in form,
        )
        webhook = webhook_service.create_webhook(db, payload, actor_for(user))
    except HTTPException as exc:
        return _webhook_modal(request, db, user, values=values, error=str(exc.detail),
                              status_code=exc.status_code)
    return _webhook_saved_response(request, db, user, f"Webhook {webhook.name!r} created.")


@router.get("/webhooks/{webhook_id}/edit")
def webhook_edit(request: Request, db: DbSession, user: WebAdmin, webhook_id: int) -> Response:
    webhook = webhook_service.get_webhook(db, webhook_id)
    return _webhook_modal(request, db, user, webhook=webhook)


@router.post("/webhooks/{webhook_id}/edit")
def webhook_update(
    request: Request, db: DbSession, user: WebAdmin, webhook_id: int, form: ParsedForm
) -> Response:
    webhook = webhook_service.get_webhook(db, webhook_id)
    values, events = _webhook_form(form)
    data: dict = {
        "name": str(form.get("name", "")).strip(),
        "url": str(form.get("url", "")).strip(),
        "events": events,
        "enabled": "enabled" in form,
    }
    secret = str(form.get("secret", "")).strip()
    if secret:  # blank keeps the stored secret; only re-entered values overwrite it
        data["secret"] = secret
    try:
        webhook = webhook_service.update_webhook(
            db, webhook_id, WebhookUpdate(**data), actor_for(user)
        )
    except HTTPException as exc:
        return _webhook_modal(request, db, user, webhook=webhook, values=values,
                              error=str(exc.detail), status_code=exc.status_code)
    return _webhook_saved_response(request, db, user, f"Webhook {webhook.name!r} updated.")


@router.post("/webhooks/{webhook_id}/delete")
def webhook_delete(request: Request, db: DbSession, user: WebAdmin, webhook_id: int) -> Response:
    try:
        webhook = webhook_service.get_webhook(db, webhook_id)
        name = webhook.name
        webhook_service.delete_webhook(db, webhook_id, actor_for(user))
    except HTTPException as exc:
        return _webhooks_response(request, db, user, error=str(exc.detail),
                                  status_code=exc.status_code)
    return _webhooks_response(request, db, user, notice=f"Webhook {name!r} deleted.")


@router.post("/webhooks/{webhook_id}/test")
def webhook_test(request: Request, db: DbSession, user: WebAdmin, webhook_id: int) -> Response:
    try:
        webhook = webhook_service.get_webhook(db, webhook_id)
    except HTTPException as exc:
        return _webhooks_response(request, db, user, error=str(exc.detail),
                                  status_code=exc.status_code)
    ok, message = webhook_service.send_test(webhook)
    if ok:
        return _webhooks_response(request, db, user,
                                  notice=f"Test event sent to {webhook.name!r}: {message}")
    return _webhooks_response(request, db, user,
                              error=f"Test event to {webhook.name!r} failed: {message}")


# --- Stolen/found reports --------------------------------------------------------


def _reports_response(
    request: Request, db: DbSession, user, *, notice: str | None = None,
    page: int = 1, close_modal: bool = False, status_code: int = 200,
) -> Response:
    context = _tab_context(db, user, "reports", notice=notice, page=page,
                           close_modal=close_modal)
    return templates.TemplateResponse(
        request, "partials/admin_tab_reports.html", context, status_code=status_code
    )


def _report_modal(
    request: Request, user, report, *, page: int = 1, notice: str | None = None
) -> Response:
    return templates.TemplateResponse(
        request,
        "partials/report_modal.html",
        {"user": user, "report": report, "page": page, "notice": notice,
         "notes_max_length": report_service.NOTES_MAX_LENGTH},
    )


@router.post("/reports/assets/{asset_id}/dismiss")
def report_dismiss(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    asset_id: int,
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    report_service.dismiss_report_for_asset(db, asset_id, actor_for(user))
    # Dismissing from the report modal targets #admin-panel like the row button
    # does; the tab partial's out-of-band swap clears #modal so the window closes
    # over the refreshed table (a no-op when no modal was open).
    return _reports_response(request, db, user, page=page, close_modal=True,
                             notice="Report dismissed.")


@router.get("/reports/{report_id}")
def report_detail(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    report_id: int,
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    """The full report in a modal — the Reports table truncates its contact cell."""
    return _report_modal(request, user, report_service.get_report(db, report_id), page=page)


@router.post("/reports/{report_id}/notes")
def report_notes(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    report_id: int,
    notes: Annotated[str, Form()] = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    report = report_service.update_report_notes(db, report_id, notes, actor_for(user))
    return _report_modal(request, user, report, page=page, notice="Notes saved.")


# --- API tokens ------------------------------------------------------------------


def _tokens_response(
    request: Request, db: DbSession, user, *, error: str | None = None,
    notice: str | None = None, new_token: str | None = None,
    new_token_name: str | None = None, status_code: int = 200,
) -> Response:
    context = _tab_context(db, user, "tokens", error=error, notice=notice, new_token=new_token,
                           new_token_name=new_token_name)
    return templates.TemplateResponse(
        request, "partials/admin_tab_tokens.html", context, status_code=status_code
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


# --- Connected apps (OAuth grants) -----------------------------------------------


@router.post("/oauth-grants/{client_pk}/{user_id}/revoke")
def oauth_grant_revoke(
    request: Request, db: DbSession, user: WebAdmin, client_pk: int, user_id: int
) -> Response:
    """Disconnect one app for one user; every token it holds stops working now.

    A grant is keyed by (client, user) rather than by a single token row, because
    refreshing rotates the row — revoking the pair is what actually ends the
    connection instead of ending one hour of it.
    """
    if not oauth_service.revoke_grant(db, client_pk, user_id, actor_for(user)):
        return _tokens_response(request, db, user,
                                error="That connected app has already been revoked.",
                                status_code=404)
    return _tokens_response(request, db, user, notice="Connected app revoked.")
