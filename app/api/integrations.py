"""Integrations API. The router is wired into ``app/api/__init__.py`` by the
orchestrator in a later step (mounted under ``/integrations``)."""

from fastapi import APIRouter, BackgroundTasks, Query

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
from app.services import integrations as service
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
    return Page(
        items=[SyncRunRead.model_validate(run) for run in items],
        page=page,
        per_page=per_page,
        total=total,
    )
