from datetime import datetime

from pydantic import BaseModel, ConfigDict


class LookupReadBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    created_at: datetime
    updated_at: datetime


class CategoryCreate(BaseModel):
    name: str
    is_computer: bool = False


class CategoryUpdate(BaseModel):
    name: str | None = None
    is_computer: bool | None = None


class CategoryRead(LookupReadBase):
    is_computer: bool


class LocationCreate(BaseModel):
    name: str


class LocationUpdate(BaseModel):
    name: str | None = None


class LocationRead(LookupReadBase):
    pass


class VendorCreate(BaseModel):
    name: str
    contact: str | None = None
    url: str | None = None


class VendorUpdate(BaseModel):
    name: str | None = None
    contact: str | None = None
    url: str | None = None


class VendorRead(LookupReadBase):
    contact: str | None
    url: str | None


class CompanyCreate(BaseModel):
    name: str
    notes: str | None = None


class CompanyUpdate(BaseModel):
    name: str | None = None
    notes: str | None = None


class CompanyRead(LookupReadBase):
    notes: str | None
