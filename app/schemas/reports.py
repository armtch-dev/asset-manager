from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models import StolenReport


class StolenReportRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    asset_id: int
    asset_tag: str | None = None
    asset_name: str | None = None
    reported_at: datetime
    reporter_name: str | None
    reporter_email: str | None
    reporter_phone: str | None
    status: str  # open | dismissed
    dismissed_at: datetime | None
    dismissed_by: str | None
    notes: str | None = None
    created_at: datetime

    @classmethod
    def from_model(cls, report: StolenReport) -> "StolenReportRead":
        read = cls.model_validate(report)
        read.asset_tag = report.asset.asset_tag if report.asset else None
        read.asset_name = report.asset.name if report.asset else None
        return read


class StolenReportUpdate(BaseModel):
    """Admin follow-up notes; the rest of a report is filed by the public page."""

    notes: str | None = None
