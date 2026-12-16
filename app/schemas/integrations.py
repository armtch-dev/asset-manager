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


class SyncModules(BaseModel):
    directory: Literal["complete", "unavailable", "unknown"]
    insights: Literal["complete", "partial", "unknown"]
    apple_mdm: Literal["complete", "partial", "unknown"]
    bindings: Literal["complete", "partial", "unknown"]

class FleetSummary(BaseModel):
    enabled: list[Literal["fleet_hardware", "fleet_security"]]
    checked: bool
    requests: int
    partial: bool = False
    last_checked_at: datetime | None = None
    apple_expiry: dict[Literal["apns_cert_expiry", "dep_access_token_expiry"], str]


class SyncSummary(BaseModel):
    quality: Literal["complete", "partial", "failed"]
    users: int
    devices: int
    assignments: int
    warnings: int
    modules: SyncModules
    fleet: FleetSummary | None = Field(None, exclude_if=lambda value: value is None)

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
    summary: SyncSummary | None = None


class SyncTriggered(BaseModel):
    sync_run_id: int
    status: str = "running"
