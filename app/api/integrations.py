"""Integrations API. The router is wired into ``app/api/__init__.py`` by the
orchestrator in a later step (mounted under ``/integrations``)."""

from fastapi import APIRouter, BackgroundTasks, Query, Response
from fastapi.responses import StreamingResponse

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.errors import problem
from app.schemas.common import Page
from app.schemas.integrations import (
    IntegrationCreate,
    IntegrationRead,
    IntegrationUpdate,
    SyncRunRead,
    SyncTriggered,
)
from app.services import identity, software_review
from app.services import integrations as service
from app.services import jumpcloud_register as register
from app.services import register_decisions as decisions
from app.services import sync as sync_service

router = APIRouter()


@router.get("", response_model=list[IntegrationRead])
def list_integrations(db: DbSession, actor: CurrentActor) -> list[IntegrationRead]:
    return [service.to_read(integration) for integration in service.list_integrations(db)]


@router.post("", response_model=IntegrationRead, status_code=201)
def create_integration(
    payload: IntegrationCreate,
    db: DbSession,
    actor: AdminActor,
    verify: bool = Query(False, description="Test the connection before saving."),
) -> IntegrationRead:
    if verify:
        ok, message = service.verify_settings(payload.provider, payload.settings)
        if not ok:
            problem(400, message)
    return service.to_read(service.create_integration(db, payload, actor))


@router.get("/{integration_id}", response_model=IntegrationRead)
def get_integration(integration_id: int, db: DbSession, actor: CurrentActor) -> IntegrationRead:
    return service.to_read(service.get_integration(db, integration_id))


@router.patch("/{integration_id}", response_model=IntegrationRead)
def update_integration(
    integration_id: int, payload: IntegrationUpdate, db: DbSession, actor: AdminActor
) -> IntegrationRead:
    return service.to_read(service.update_integration(db, integration_id, payload, actor))


@router.delete("/{integration_id}", status_code=204)
def delete_integration(integration_id: int, db: DbSession, actor: AdminActor) -> None:
    service.delete_integration(db, integration_id, actor)


@router.get("/{integration_id}/conflicts")
def identity_conflicts(integration_id: int, db: DbSession, actor: AdminActor, response: Response) -> list[dict]:
    response.headers["Cache-Control"] = "private, no-store"
    return identity.list_groups(db, integration_id, actor)


@router.post("/{integration_id}/conflicts/{conflict_id}")
def resolve_identity(integration_id: int, conflict_id: int, payload: identity.Resolution,
                     db: DbSession, actor: AdminActor) -> dict:
    return identity.resolve(db, integration_id, conflict_id, payload, actor)


@router.get("/{integration_id}/software")
def review_software(
    integration_id: int, db: DbSession, actor: AdminActor, response: Response,
    section: software_review.Section | None = None,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return software_review.report(db, integration_id, section)


@router.get("/{integration_id}/software/applications/{application_id}")
def review_plans(
    integration_id: int, application_id: str, db: DbSession, actor: AdminActor, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return software_review.report(db, integration_id, "applications", application_id=application_id)


@router.get("/{integration_id}/register/capabilities")
def register_capabilities(
    integration_id: int, db: DbSession, actor: AdminActor, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return register.capabilities(db, integration_id)


@router.get("/{integration_id}/register")
def compare_register(
    integration_id: int, db: DbSession, actor: AdminActor, response: Response,
    kind: register.Kind = "devices",
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return register.compare(db, integration_id, kind)


@router.get("/{integration_id}/register/export.csv")
def export_register(
    integration_id: int, db: DbSession, actor: AdminActor, kind: register.Kind = "devices",
) -> StreamingResponse:
    report = register.compare(db, integration_id, kind)
    return StreamingResponse(register.export(report), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="jumpcloud-{kind}.csv"',
        "Cache-Control": "no-store",
    })


@router.get("/{integration_id}/register/{kind}/{record_id}/review")
def review_register_record(
    integration_id: int, kind: register.Kind, record_id: str, db: DbSession,
    actor: AdminActor, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return decisions.review(db, integration_id, kind, record_id, actor)


@router.post("/{integration_id}/register/{kind}/{record_id}/decisions")
def decide_register_record(
    integration_id: int, kind: register.Kind, record_id: str, db: DbSession,
    actor: AdminActor, payload: decisions.Decision,
) -> dict:
    return decisions.decide(db, integration_id, kind, record_id, actor, payload)


@router.get("/{integration_id}/register/{kind}/{record_id}/history")
def register_history(
    integration_id: int, kind: register.Kind, record_id: str, db: DbSession,
    actor: AdminActor, response: Response,
) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    return register.history(db, integration_id, kind, record_id)


@router.get("/{integration_id}/register/systems/{system_id}")
def register_summary(
    integration_id: int, system_id: str, db: DbSession, actor: AdminActor, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return register.summary(db, integration_id, system_id)


@router.post("/{integration_id}/sync", response_model=SyncTriggered, status_code=202)
def trigger_sync(
    integration_id: int,
    background_tasks: BackgroundTasks,
    db: DbSession,
    actor: AdminActor,
) -> SyncTriggered:
    """Create the run row synchronously (so its id can be returned with the 202)
    and hand execution to a background task with its own DB session."""
    integration = service.get_integration(db, integration_id)
    run = sync_service.create_run(db, integration)
    background_tasks.add_task(sync_service.execute_run, run.id)
    return SyncTriggered(sync_run_id=run.id)


@router.get("/{integration_id}/runs", response_model=Page[SyncRunRead])
def list_runs(
    integration_id: int,
    db: DbSession,
    actor: CurrentActor,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> Page[SyncRunRead]:
    items, total = service.list_runs(db, integration_id, page=page, per_page=per_page)
    rows = [SyncRunRead.model_validate(run) for run in items]
    if actor.role != "admin":
        for row in rows:
            row.log = ""
    return Page(
        items=rows,
        page=page,
        per_page=per_page,
        total=total,
    )
