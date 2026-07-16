from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.constants import BILLING_CYCLES, LICENSE_MODELS, LICENSE_STATUSES
from app.models import License

BillingCycle = Literal[BILLING_CYCLES]  # type: ignore[valid-type]
LicenseModel = Literal[LICENSE_MODELS]  # type: ignore[valid-type]
LicenseStatus = Literal[LICENSE_STATUSES]  # type: ignore[valid-type]


class LicenseCreate(BaseModel):
    software_name: str
    company_id: int | None = None
    provider_id: int | None = None
    billing_cycle: BillingCycle = "yearly"
    license_model: LicenseModel = "per_license"
    seat_count: int | None = None
    cost_per_user: float | None = None
    total_cost: float | None = None
    currency: str = "USD"
    renewal_date: date | None = None
    status: LicenseStatus = "active"
    notes: str | None = None


class LicenseUpdate(BaseModel):
    software_name: str | None = None
    company_id: int | None = None
    provider_id: int | None = None
    billing_cycle: BillingCycle | None = None
    license_model: LicenseModel | None = None
    seat_count: int | None = None
    cost_per_user: float | None = None
    total_cost: float | None = None
    currency: str | None = None
    renewal_date: date | None = None
    status: LicenseStatus | None = None
    notes: str | None = None


class LicenseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    software_name: str
    company_id: int | None
    company_name: str | None = None
    provider_id: int | None
    provider_name: str | None = None
    billing_cycle: str
    license_model: str
    seat_count: int | None
    cost_per_user: float | None
    total_cost: float | None
    currency: str
    renewal_date: date | None
    status: str
    notes: str | None
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, license: License) -> "LicenseRead":
        read = cls.model_validate(license)
        read.company_name = license.company.name if license.company else None
        read.provider_name = license.provider.name if license.provider else None
        return read
