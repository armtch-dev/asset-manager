from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.integrations import decrypt_settings
from app.models import SyncRun
from app.schemas.integrations import IntegrationCreate, IntegrationUpdate
from app.services import integrations as service
from app.services import sync as sync_service
from app.web import templates
from app.web.deps import DbSession, WebAdmin, WebUser, actor_for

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
    return templates.TemplateResponse(
        request,
        "integrations.html",
        {
            "user": user,
            "active_nav": "integrations",
            "integrations": service.list_integrations(db),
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
        },
        status_code=status_code,
    )


@router.get("/new")
def integration_new(request: Request, db: DbSession, user: WebAdmin) -> Response:
    return _modal(request, db, user)


@router.post("/new")
async def integration_create(request: Request, db: DbSession, user: WebAdmin) -> Response:
    form = await request.form()
    provider = str(form.get("provider", "jumpcloud"))
    fields = PROVIDER_FIELDS.get(provider, ())
    settings = {f: str(form.get(f, "")).strip() for f in fields if str(form.get(f, "")).strip()}
    values = {key: str(value) for key, value in form.items() if isinstance(value, str)}
    name = str(form.get("name", "")).strip()
    if not name:
        return _modal(request, db, user, values=values, error="Name is required.",
                      status_code=422)
    try:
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
async def integration_update(
    request: Request, db: DbSession, user: WebAdmin, integration_id: int
) -> Response:
    integration = service.get_integration(db, integration_id)
    form = await request.form()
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
        if entered:
            # Masked values stay untouched; only re-entered fields overwrite stored secrets.
            data["settings"] = {**decrypt_settings(integration.settings_encrypted), **entered}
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
        request, "partials/run_row.html", {"run": run}, status_code=202
    )


@router.get("/runs/{run_id}/row")
def run_row(request: Request, db: DbSession, user: WebUser, run_id: int) -> Response:
    run = db.get(SyncRun, run_id, options=(selectinload(SyncRun.integration),))
    if run is None:
        return Response(status_code=200)
    return templates.TemplateResponse(request, "partials/run_row.html", {"run": run})
