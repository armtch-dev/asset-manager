"""Webhooks API: CRUD, send-test, and per-webhook delivery history.

Mutations and the test endpoint are admin-only; reads (with masked secrets)
are available to any authenticated actor.
"""

from fastapi import APIRouter, Query

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.schemas.webhooks import (
    WebhookCreate,
    WebhookDeliveryRead,
    WebhookRead,
    WebhookTestResult,
    WebhookUpdate,
)
from app.services import webhooks as service

router = APIRouter()


@router.get("/events", response_model=list[str])
def list_events(actor: CurrentActor) -> list[str]:
    """The event catalog a webhook can subscribe to."""
    return list(service.EVENTS)


@router.get("", response_model=list[WebhookRead])
def list_webhooks(db: DbSession, actor: CurrentActor) -> list[WebhookRead]:
    return [service.to_read(webhook) for webhook in service.list_webhooks(db)]


@router.post("", response_model=WebhookRead, status_code=201)
def create_webhook(payload: WebhookCreate, db: DbSession, actor: AdminActor) -> WebhookRead:
    return service.to_read(service.create_webhook(db, payload, actor))


@router.get("/{webhook_id}", response_model=WebhookRead)
def get_webhook(webhook_id: int, db: DbSession, actor: CurrentActor) -> WebhookRead:
    return service.to_read(service.get_webhook(db, webhook_id))


@router.patch("/{webhook_id}", response_model=WebhookRead)
def update_webhook(
    webhook_id: int, payload: WebhookUpdate, db: DbSession, actor: AdminActor
) -> WebhookRead:
    return service.to_read(service.update_webhook(db, webhook_id, payload, actor))


@router.delete("/{webhook_id}", status_code=204)
def delete_webhook(webhook_id: int, db: DbSession, actor: AdminActor) -> None:
    service.delete_webhook(db, webhook_id, actor)


@router.post("/{webhook_id}/test", response_model=WebhookTestResult)
def send_test(webhook_id: int, db: DbSession, actor: AdminActor) -> WebhookTestResult:
    webhook = service.get_webhook(db, webhook_id)
    ok, message = service.send_test(webhook)
    return WebhookTestResult(ok=ok, message=message)


@router.get("/{webhook_id}/deliveries", response_model=list[WebhookDeliveryRead])
def list_deliveries(
    webhook_id: int,
    db: DbSession,
    actor: CurrentActor,
    limit: int = Query(20, ge=1, le=200),
) -> list[WebhookDeliveryRead]:
    deliveries = service.list_deliveries(db, webhook_id, limit=limit)
    return [WebhookDeliveryRead.model_validate(delivery) for delivery in deliveries]
