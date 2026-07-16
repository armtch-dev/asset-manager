from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.constants import CONTRACT_TYPES, SOURCES
from app.models import Person

ContractType = Literal[CONTRACT_TYPES]  # type: ignore[valid-type]
Source = Literal[SOURCES]  # type: ignore[valid-type]


class PersonCreate(BaseModel):
    full_name: str
    email: str
    contract_type: ContractType = "full_time"
    department: str | None = None
    title: str | None = None
    location_id: int | None = None
    notes: str | None = None
    is_active: bool = True


class PersonUpdate(BaseModel):
    full_name: str | None = None
    email: str | None = None
    contract_type: ContractType | None = None
    department: str | None = None
    title: str | None = None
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
