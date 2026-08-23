from datetime import date

from pydantic import BaseModel, Field


class WarrantyProposal(BaseModel):
    sources: list[str]
    purchase_date: date | None = None
    warranty_expires: date | None = None
    coverage_status: str | None = None
    release_year: int | None = None
    model_hint: str | None = None
    warnings: list[str]


class WarrantyApply(BaseModel):
    purchase_date: date | None = None
    warranty_expires: date | None = None
    release_year: int | None = Field(None, ge=1990, le=2100)
