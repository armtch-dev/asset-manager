from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class WebhookCreate(BaseModel):
    name: str
    url: str
    secret: str | None = None
    events: list[str] = Field(default_factory=list)
    enabled: bool = True


class WebhookUpdate(BaseModel):
    name: str | None = None
    url: str | None = None
    # None keeps the stored secret; an empty string clears it; any other value
    # replaces it (masked values are never round-tripped back).
    secret: str | None = None
    events: list[str] | None = None
    enabled: bool | None = None


class WebhookRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    url: str
    secret: str | None = None  # always masked, never plaintext
    events: list[str]
    enabled: bool
    last_delivery_at: datetime | None
    last_delivery_status: str | None
    created_at: datetime
    updated_at: datetime


class WebhookDeliveryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    webhook_id: int
    event: str
    payload: dict
    attempts: int
    status: str
    response_code: int | None
    created_at: datetime


class WebhookTestResult(BaseModel):
    ok: bool
    message: str
