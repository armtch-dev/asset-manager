from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.constants import CONTRACT_TYPES, SOURCES
from app.models import Person
from app.schemas.common import Email, Name, PatchInput, RecordInput

ContractType = Literal[CONTRACT_TYPES]  # type: ignore[valid-type]
Source = Literal[SOURCES]  # type: ignore[valid-type]


class PersonCreate(RecordInput):
    full_name: Name
    email: Email
    contract_type: ContractType = "full_time"
    department: Annotated[str, StringConstraints(max_length=100)] | None = None
    title: Annotated[str, StringConstraints(max_length=150)] | None = None
    location_id: int | None = None
    notes: str | None = None
    is_active: bool = True


class PersonUpdate(PatchInput):
    nonnullable_fields = ("full_name", "email", "contract_type", "is_active")

    full_name: Name | None = None
    email: Email | None = None
    contract_type: ContractType | None = None
    department: Annotated[str, StringConstraints(max_length=100)] | None = None
    title: Annotated[str, StringConstraints(max_length=150)] | None = None
    location_id: int | None = None
    notes: str | None = None
    is_active: bool | None = None


class PersonRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    full_name: str
    email: str
    contract_type: str
    department: str | None
    title: str | None
    location_id: int | None
    location_name: str | None = None
    notes: str | None
    is_active: bool
    source: str
    external_id: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, person: Person) -> "PersonRead":
        read = cls.model_validate(person)
        read.location_name = person.location.name if person.location else None
        return read
