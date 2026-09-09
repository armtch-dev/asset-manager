from datetime import datetime
from typing import Annotated, ClassVar, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
)

T = TypeVar("T")


class Page[T](BaseModel):
    items: list[T]
    page: int
    per_page: int
    total: int


class AuditEntryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    actor: str
    action: str
    entity_type: str
    entity_id: int | None
    diff: dict


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Currency = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Z]{3}$")]
Email = Annotated[str, StringConstraints(
    strip_whitespace=True, to_lower=True, max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$"
)]
Money = Annotated[float, Field(ge=0, le=9999999999.99, allow_inf_nan=False)]
SeatCount = Annotated[int, Field(ge=0, le=2147483647)]


class RecordInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class PatchInput(RecordInput):
    nonnullable_fields: ClassVar[tuple[str, ...]] = ()

    @field_validator("*", mode="before")
    @classmethod
    def reject_null(cls, value, info: ValidationInfo):
        if value is None and info.field_name in cls.nonnullable_fields:
            raise ValueError(f"{info.field_name} cannot be null")
        return value
