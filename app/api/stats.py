from fastapi import APIRouter
from pydantic import BaseModel

from app.api.deps import CurrentActor, DbSession
from app.schemas.common import AuditEntryRead
from app.services.stats import dashboard_stats

router = APIRouter()


class AssetStats(BaseModel):
    total: int
    assigned: int
    in_stock: int
    in_repair: int
    retired: int
    expiring_within_90_days: int
    past_end_of_life: int


class CategoryCount(BaseModel):
    name: str
    count: int


class EndOfLifeYearCount(BaseModel):
    year: int
    count: int


class DashboardStats(BaseModel):
    assets: AssetStats
    license_renewals_within_90_days: int
    assets_by_category: list[CategoryCount]
    end_of_life_by_year: list[EndOfLifeYearCount]
    end_of_life_overdue: int
    recent_activity: list[AuditEntryRead]


@router.get("/stats", response_model=DashboardStats)
def stats(db: DbSession, actor: CurrentActor) -> DashboardStats:
    return DashboardStats.model_validate(dashboard_stats(db))
