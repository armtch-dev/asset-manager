from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Provider = Literal["jumpcloud", "intune"]


class IntegrationCreate(BaseModel):
    provider: Provider
    name: str
    enabled: bool = True
    settings: dict = Field(default_factory=dict)
    sync_interval_minutes: int = Field(360, ge=1)


class IntegrationUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    settings: dict | None = None  # replaces the whole settings dict when provided
    sync_interval_minutes: int | None = Field(None, ge=1)


class IntegrationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    provider: str
    name: str
    enabled: bool
    settings: dict = Field(default_factory=dict)  # always masked, never plaintext
    sync_interval_minutes: int
    last_sync_at: datetime | None
    last_sync_status: str | None
    created_at: datetime
    updated_at: datetime


class SyncRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    integration_id: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    created_count: int
    updated_count: int
    skipped_count: int
    error_count: int
    log: str


class SyncTriggered(BaseModel):
    sync_run_id: int
    status: str = "running"
