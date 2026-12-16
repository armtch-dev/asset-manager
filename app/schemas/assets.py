from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.constants import ASSET_CONDITIONS, ASSET_STATUSES, SOURCES
from app.models import Asset, Assignment
from app.schemas.common import AuditEntryRead, Currency, Money, Name, PatchInput, RecordInput

AssetAttention = Literal["past_eol", "expiring"]
AssetStatus = Literal[ASSET_STATUSES]  # type: ignore[valid-type]
AssetCondition = Literal[ASSET_CONDITIONS]  # type: ignore[valid-type]
Source = Literal[SOURCES]  # type: ignore[valid-type]


class AssetCreate(RecordInput):
    asset_tag: Annotated[str, StringConstraints(min_length=1, max_length=50)] | None = None
    serial_number: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    name: Name
    category_id: int
    status: AssetStatus = "in_stock"
    condition: AssetCondition | None = None
    brand: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    model: Annotated[str, StringConstraints(min_length=1, max_length=150)] | None = None
    purchase_date: date | None = None
    cost: Money | None = None
    currency: Currency = "USD"
    warranty_expires: date | None = None
    end_of_life_date: date | None = None
    vendor_id: int | None = None
    location_id: int | None = None
    company_id: int | None = None
    notes: str | None = None
    custom_fields: dict = Field(default_factory=dict)

    @field_validator("status")
    @classmethod
    def require_assignment_action(cls, value):
        if value == "assigned":
            raise ValueError("Use the assign action to assign an asset to a person")
        return value


class AssetUpdate(PatchInput):
    nonnullable_fields = ("asset_tag", "name", "category_id", "status", "currency", "custom_fields")

    asset_tag: Annotated[str, StringConstraints(min_length=1, max_length=50)] | None = None
    serial_number: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    name: Name | None = None
    category_id: int | None = None
    status: AssetStatus | None = None
    condition: AssetCondition | None = None
    brand: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    model: Annotated[str, StringConstraints(min_length=1, max_length=150)] | None = None
    purchase_date: date | None = None
    cost: Money | None = None
    currency: Currency | None = None
    warranty_expires: date | None = None
    end_of_life_date: date | None = None
    vendor_id: int | None = None
    location_id: int | None = None
    company_id: int | None = None
    notes: str | None = None
    custom_fields: dict | None = None


class AssetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    asset_tag: str
    serial_number: str | None
    name: str
    category_id: int
    category_name: str | None = None
    status: str
    condition: str | None
    brand: str | None
    model: str | None
    purchase_date: date | None
    cost: float | None
    currency: str
    warranty_expires: date | None
    end_of_life_date: date | None
    vendor_id: int | None
    vendor_name: str | None = None
    location_id: int | None
    location_name: str | None = None
    company_id: int | None
    company_name: str | None = None
    notes: str | None
    custom_fields: dict
    source: str
    external_id: str | None
    assigned_to: int | None = None
    assignee_name: str | None = None
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, asset: Asset) -> "AssetRead":
        open_assignment = asset.open_assignment
        read = cls.model_validate(asset)
        read.category_name = asset.category.name if asset.category else None
        read.vendor_name = asset.vendor.name if asset.vendor else None
        read.location_name = asset.location.name if asset.location else None
        read.company_name = asset.company.name if asset.company else None
        if open_assignment:
            read.assigned_to = open_assignment.person_id
            read.assignee_name = open_assignment.person.full_name
        return read


class BulkUpdateRequest(BaseModel):
    ids: list[int] = Field(min_length=1)
    status: AssetStatus | None = None
    category_id: int | None = None
    location_id: int | None = None
    company_id: int | None = None
    condition: AssetCondition | None = None


class BulkDeleteRequest(BaseModel):
    ids: list[int] = Field(min_length=1)


class BulkUpdateResult(BaseModel):
    updated: int
    skipped: int


class BulkDeleteResult(BaseModel):
    deleted: int


class BulkAssignRequest(BaseModel):
    ids: list[int] = Field(min_length=1)
    person_id: int


class BulkAssignResult(BaseModel):
    assigned: int


class AssignRequest(BaseModel):
    """Body for both ``/assign`` and ``/reassign`` — the new holder plus an
    optional handover note; they differ only in the starting state they accept."""

    person_id: int
    note: str | None = None


class SharedDeviceRequest(BaseModel):
    shared: bool


class AssignmentSyncRequest(BaseModel):
    """``True`` detaches the asset's assignment from its connector binding."""

    ignored: bool


class AssignmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    asset_id: int
    person_id: int
    person_name: str | None = None
    assigned_at: datetime
    returned_at: datetime | None
    assigned_by: str | None
    note: str | None

    @classmethod
    def from_model(cls, assignment: Assignment) -> "AssignmentRead":
        read = cls.model_validate(assignment)
        read.person_name = assignment.person.full_name if assignment.person else None
        return read


class AssetHistory(BaseModel):
    assignments: list[AssignmentRead]
    audit: list[AuditEntryRead]
