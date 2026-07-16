from fastapi import APIRouter
from pydantic import BaseModel

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.models import Category, Company, Location, Vendor
from app.schemas.lookups import (
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    CompanyCreate,
    CompanyRead,
    CompanyUpdate,
    LocationCreate,
    LocationRead,
    LocationUpdate,
    VendorCreate,
    VendorRead,
    VendorUpdate,
)
from app.services import lookups as service

router = APIRouter()


def _register(
    prefix: str,
    model: type,
    create_schema: type[BaseModel],
    update_schema: type[BaseModel],
    read_schema: type[BaseModel],
) -> None:
    @router.get(f"/{prefix}", response_model=list[read_schema])
    def list_items(db: DbSession, actor: CurrentActor) -> list:
        return service.list_items(db, model)

    @router.post(f"/{prefix}", response_model=read_schema, status_code=201)
    def create_item(payload: create_schema, db: DbSession, actor: AdminActor):
        return service.create_item(db, model, payload.model_dump(), actor)

    @router.get(f"/{prefix}/{{item_id}}", response_model=read_schema)
    def get_item(item_id: int, db: DbSession, actor: CurrentActor):
        return service.get_item(db, model, item_id)

    @router.patch(f"/{prefix}/{{item_id}}", response_model=read_schema)
    def update_item(item_id: int, payload: update_schema, db: DbSession, actor: AdminActor):
        return service.update_item(
            db, model, item_id, payload.model_dump(exclude_unset=True), actor
        )

    @router.delete(f"/{prefix}/{{item_id}}", status_code=204)
    def delete_item(item_id: int, db: DbSession, actor: AdminActor) -> None:
        service.delete_item(db, model, item_id, actor)


_register("categories", Category, CategoryCreate, CategoryUpdate, CategoryRead)
_register("locations", Location, LocationCreate, LocationUpdate, LocationRead)
_register("vendors", Vendor, VendorCreate, VendorUpdate, VendorRead)
_register("companies", Company, CompanyCreate, CompanyUpdate, CompanyRead)
