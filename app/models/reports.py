from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.assets import Asset
from app.models.base import Base, utcnow


class StolenReport(Base):
    """A lost/stolen report filed from a public QR tag page.

    One row per filing, kept forever: dismissing a report closes it (status
    ``dismissed``) instead of deleting it, so the admin Reports tab can show the
    full history of an asset — including a device reported, cleared, and then
    reported again. ``asset.custom_fields["stolen_report"]`` still carries the
    "currently reported" flag that drives the asset-detail banner; these rows are
    the durable log behind it.
    """

    __tablename__ = "stolen_report"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), index=True)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reporter_name: Mapped[str | None] = mapped_column(String(200))
    reporter_email: Mapped[str | None] = mapped_column(String(200))
    reporter_phone: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(10), default="open")  # open|dismissed
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_by: Mapped[str | None] = mapped_column(String(200))
    #: Free-text admin follow-up ("police report filed", "device recovered"),
    #: edited from the report modal in the admin Reports tab.
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    asset: Mapped[Asset] = relationship()
