from datetime import datetime
from typing import TypeVar

from pydantic import BaseModel, ConfigDict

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
