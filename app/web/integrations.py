from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.integrations import decrypt_settings
from app.models import SyncRun
from app.schemas.integrations import IntegrationCreate, IntegrationUpdate
from app.services import identity, jumpcloud_scope, software_review
from app.services import integrations as service
from app.services import jumpcloud_register as register
from app.services import register_decisions as decisions
from app.services import sync as sync_service
from app.web import templates
from app.web.deps import DbSession, WebAdmin, WebUser, actor_for
from app.web.forms import ParsedForm

router = APIRouter(prefix="/integrations")

PROVIDER_FIELDS: dict[str, tuple[str, ...]] = {
    "jumpcloud": ("api_key",),
    "intune": ("tenant_id", "client_id", "client_secret"),
}
#: Provider display names come from the sync engine's single label source
#: (app.services.sync.provider_label), not a second table.
PROVIDER_LABELS = {provider: sync_service.provider_label(provider) for provider in service.PROVIDERS}
RECENT_RUNS = 20


def _recent_runs(db: DbSession) -> list[SyncRun]:
    return list(
        db.scalars(
            select(SyncRun)
            .options(selectinload(SyncRun.integration))
            .order_by(SyncRun.id.desc())
            .limit(RECENT_RUNS)
        ).all()
    )


@router.get("")
def integrations_page(request: Request, db: DbSession, user: WebUser) -> Response:
    integrations = service.list_integrations(db)
    previews = {
        row.id for row in integrations if user.role == "admin" and row.provider == "jumpcloud"
        and service.masked_settings(row).get("assets_preview") is True
    }
    return templates.TemplateResponse(
        request,
        "integrations.html",
        {
            "user": user,
            "active_nav": "integrations",
            "integrations": integrations,
            "previews": previews,
            "software_feed": service.software_feed(db) if user.role == "admin" else None,
            "runs": _recent_runs(db),
            "provider_labels": PROVIDER_LABELS,
        },
    )


def _modal(
    request: Request,
    db: DbSession,
    user,
    *,
    integration=None,
    values: dict | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    masked = service.masked_settings(integration) if integration is not None else {}
    if integration and integration.provider == "jumpcloud":
        titles = decrypt_settings(integration.settings_encrypted).get("software_titles", [])
        masked["software_titles"] = "\n".join(titles)
    return templates.TemplateResponse(
        request,
        "partials/integration_modal.html",
        {
            "user": user,
            "integration": integration,
            "values": values or {},
            "masked": masked,
            "error": error,
            "provider_labels": PROVIDER_LABELS,
            "jumpcloud_exists": integration is None and any(
                row.provider == "jumpcloud" for row in service.list_integrations(db)
            ),
        },
        status_code=status_code,
    )


def _software_settings(form) -> dict:
    if "software_control" not in form:
        return {}
    titles = str(form.get("software_titles", "")).splitlines()
    return {**{flag: flag in form for flag in jumpcloud_scope.SOFTWARE_FLAGS},
            "software_titles": list(dict.fromkeys(t.strip() for t in titles if t.strip()))}


def _fleet_settings(form, stored: dict) -> dict:
    if "fleet_control" not in form:
        return {}
    changes = {}
    for key in jumpcloud_scope.FLEET_FLAGS:
        if (key in form) != stored.get(key, False):
            changes[key] = key in form
    for key, (default, _, _) in jumpcloud_scope.FLEET_LIMITS.items():
        if key in form:
            value = int(str(form[key]))
            if value != stored.get(key, default):
                changes[key] = value
    return changes


@router.get("/new")
def integration_new(request: Request, db: DbSession, user: WebAdmin) -> Response:
    return _modal(request, db, user)


@router.post("/new")
def integration_create(request: Request, db: DbSession, user: WebAdmin, form: ParsedForm) -> Response:
    provider = str(form.get("provider", "jumpcloud"))
    fields = PROVIDER_FIELDS.get(provider, ())
    settings = {f: str(form.get(f, "")).strip() for f in fields if str(form.get(f, "")).strip()}
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    name = str(form.get("name", "")).strip()
    if not name:
        return _modal(request, db, user, values=values, error="Name is required.",
                      status_code=422)
    try:
        if provider == "jumpcloud":
            settings.update(_fleet_settings(form, {}))
            settings.update(_software_settings(form))
        if provider == "jumpcloud" and "assets_preview" in form:
            settings["assets_preview"] = True
            if "assets_approvals" in form:
                settings["assets_approvals"] = True
        payload = IntegrationCreate(
            provider=provider,
            name=name,
            enabled="enabled" in form,
            settings=settings,
            sync_interval_minutes=int(str(form.get("sync_interval_minutes", "360")) or 360),
        )
        service.create_integration(db, payload, actor_for(user))
    except (HTTPException, ValueError) as exc:
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        status = exc.status_code if isinstance(exc, HTTPException) else 422
        return _modal(request, db, user, values=values, error=detail, status_code=status)
    return Response(status_code=200, headers={"HX-Redirect": "/integrations"})


@router.get("/{integration_id}/edit")
def integration_edit(
    request: Request, db: DbSession, user: WebAdmin, integration_id: int
) -> Response:
    integration = service.get_integration(db, integration_id)
    return _modal(request, db, user, integration=integration)


@router.post("/{integration_id}/edit")
def integration_update(
    request: Request, db: DbSession, user: WebAdmin, integration_id: int, form: ParsedForm
) -> Response:
    integration = service.get_integration(db, integration_id)
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    fields = PROVIDER_FIELDS.get(integration.provider, ())
    entered = {f: str(form.get(f, "")).strip() for f in fields if str(form.get(f, "")).strip()}
    data: dict = {
        "name": str(form.get("name", "")).strip() or integration.name,
        "enabled": "enabled" in form,
    }
    try:
        data["sync_interval_minutes"] = int(
            str(form.get("sync_interval_minutes", "")) or integration.sync_interval_minutes
        )
        if integration.provider == "jumpcloud" and "software_control" in form:
            current = decrypt_settings(integration.settings_encrypted)
            entered.update({k: v for k, v in _software_settings(form).items()
                            if current.get(k, [] if k == "software_titles" else False) != v})
        if integration.provider == "jumpcloud" and "fleet_control" in form:
            entered.update(_fleet_settings(form, service.masked_settings(integration)))
        if integration.provider == "jumpcloud" and "preview_control" in form:
            enabled = "assets_preview" in form
            stored = service.masked_settings(integration)
            if enabled != bool(stored.get("assets_preview")):
                entered["assets_preview"] = enabled
            approvals = enabled and "assets_approvals" in form
            if approvals != bool(stored.get("assets_approvals")):
                entered["assets_approvals"] = approvals
        if entered:
            # Masked values stay untouched; only re-entered fields overwrite stored secrets.
            settings = decrypt_settings(integration.settings_encrypted)
            if integration.provider == "jumpcloud":
                settings.pop("org_id", None)
            data["settings"] = {**settings, **entered}
        service.update_integration(db, integration_id, IntegrationUpdate(**data), actor_for(user))
    except (HTTPException, ValueError) as exc:
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        status = exc.status_code if isinstance(exc, HTTPException) else 422
        return _modal(request, db, user, integration=integration, values=values, error=detail,
                      status_code=status)
    return Response(status_code=200, headers={"HX-Redirect": "/integrations"})


@router.post("/{integration_id}/delete")
def integration_delete(
    request: Request, db: DbSession, user: WebAdmin, integration_id: int
) -> Response:
    service.delete_integration(db, integration_id, actor_for(user))
    return Response(status_code=200, headers={"HX-Redirect": "/integrations"})


@router.get("/{integration_id}/conflicts")
def identity_conflicts(request: Request, integration_id: int, db: DbSession, user: WebAdmin) -> Response:
    return templates.TemplateResponse(request, "identity_conflicts.html", {
        "user": user, "active_nav": "integrations", "integration_id": integration_id,
        "groups": identity.list_groups(db, integration_id, actor_for(user)),
    }, headers={"Cache-Control": "private, no-store"})


@router.post("/{integration_id}/conflicts/{conflict_id}")
def resolve_identity(integration_id: int, conflict_id: int, db: DbSession, user: WebAdmin,
                     form: ParsedForm) -> Response:
    try:
        payload = identity.Resolution.model_validate(dict(form))
    except ValidationError:
        raise HTTPException(422, "Choose a resolution and enter a reason (1–400 characters).") from None
    identity.resolve(db, integration_id, conflict_id, payload, actor_for(user))
    return RedirectResponse(f"/integrations/{integration_id}/conflicts#conflict-{conflict_id}", 303)


@router.get("/{integration_id}/software")
def review_software(
    request: Request, integration_id: int, db: DbSession, user: WebAdmin,
    section: software_review.Section | None = None,
) -> Response:
    return templates.TemplateResponse(request, "software_review.html", {
        "user": user, "active_nav": "licenses", "integration_id": integration_id,
        "report": software_review.report(db, integration_id, section),
    }, headers={"Cache-Control": "private, no-store"})


@router.get("/{integration_id}/software/applications/{application_id}")
def review_plans(
    request: Request, integration_id: int, application_id: str, db: DbSession, user: WebAdmin,
) -> Response:
    try:
        report = software_review.report(db, integration_id, "applications", application_id=application_id)
    except HTTPException as exc:
        return templates.TemplateResponse(request, "partials/software_plans.html", {
            "error": exc.detail,
        }, status_code=exc.status_code, headers={"Cache-Control": "private, no-store"})
    return templates.TemplateResponse(request, "partials/software_plans.html", {
        "report": report,
    }, headers={"Cache-Control": "private, no-store"})


@router.get("/{integration_id}/register/capabilities")
def register_capabilities(
    request: Request, integration_id: int, db: DbSession, user: WebAdmin,
) -> Response:
    return templates.TemplateResponse(request, "partials/register_modal.html", {
        "capabilities": register.capabilities(db, integration_id),
    }, headers={"Cache-Control": "no-store"})


@router.get("/{integration_id}/register")
def compare_register(
    request: Request, integration_id: int, db: DbSession, user: WebAdmin,
    kind: register.Kind = "devices",
) -> Response:
    return templates.TemplateResponse(request, "jumpcloud_register.html", {
        "user": user, "active_nav": "integrations", "integration_id": integration_id,
        "report": register.compare(db, integration_id, kind),
        "approvals": service.masked_settings(service.get_integration(db, integration_id)).get(
            "assets_approvals", False
        ),
    }, headers={"Cache-Control": "no-store"})


@router.get("/{integration_id}/register/{kind}/{record_id}/review")
def review_register_record(
    request: Request, integration_id: int, kind: register.Kind, record_id: str,
    db: DbSession, user: WebAdmin,
) -> Response:
    try:
        result = decisions.review(db, integration_id, kind, record_id, actor_for(user))
    except HTTPException as exc:
        return templates.TemplateResponse(request, "partials/register_review.html", {
            "error": exc.detail,
        }, status_code=exc.status_code)
    return templates.TemplateResponse(request, "partials/register_review.html", {
        "review": result, "integration_id": integration_id,
    }, headers={"Cache-Control": "no-store"})


@router.post("/{integration_id}/register/{kind}/{record_id}/decisions")
def decide_register_record(
    request: Request, integration_id: int, kind: register.Kind, record_id: str,
    db: DbSession, user: WebAdmin, form: ParsedForm,
) -> Response:
    try:
        payload = decisions.Decision.model_validate(dict(form))
        decisions.decide(db, integration_id, kind, record_id, actor_for(user), payload)
    except (ValidationError, HTTPException) as exc:
        message = exc.detail if isinstance(exc, HTTPException) else "Choose an action and enter a reason."
        return templates.TemplateResponse(request, "partials/register_review.html", {
            "error": message,
        }, status_code=exc.status_code if isinstance(exc, HTTPException) else 422)
    return Response(headers={"HX-Redirect": f"/integrations/{integration_id}/register?kind={kind}"})


@router.get("/{integration_id}/register/{kind}/{record_id}/history")
def register_history(
    request: Request, integration_id: int, kind: register.Kind, record_id: str,
    db: DbSession, user: WebAdmin,
) -> Response:
    return templates.TemplateResponse(request, "partials/register_modal.html", {
        "events": register.history(db, integration_id, kind, record_id),
    }, headers={"Cache-Control": "no-store"})


@router.get("/{integration_id}/register/systems/{system_id}")
def register_summary(
    request: Request, integration_id: int, system_id: str, db: DbSession, user: WebAdmin,
) -> Response:
    return templates.TemplateResponse(request, "partials/register_modal.html", {
        "summary": register.summary(db, integration_id, system_id),
    }, headers={"Cache-Control": "no-store"})


@router.post("/{integration_id}/sync")
def integration_sync(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    integration_id: int,
    background_tasks: BackgroundTasks,
) -> Response:
    integration = service.get_integration(db, integration_id)
    run = sync_service.create_run(db, integration)
    background_tasks.add_task(sync_service.execute_run, run.id)
    run.integration = integration
    return templates.TemplateResponse(
        request, "partials/run_row.html", {"run": run, "user": user}, status_code=202
    )


@router.get("/runs/{run_id}/row")
def run_row(request: Request, db: DbSession, user: WebUser, run_id: int) -> Response:
    run = db.get(SyncRun, run_id, options=(selectinload(SyncRun.integration),))
    if run is None:
        return Response(status_code=200)
    return templates.TemplateResponse(request, "partials/run_row.html", {"run": run, "user": user})
