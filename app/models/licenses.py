from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin
from app.models.lookups import Company, Vendor


class License(TimestampMixin, Base):
    __tablename__ = "license"

    id: Mapped[int] = mapped_column(primary_key=True)
    software_name: Mapped[str] = mapped_column(String(200))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id"), index=True)
    provider_id: Mapped[int | None] = mapped_column(ForeignKey("vendor.id"))
    billing_cycle: Mapped[str] = mapped_column(String(10), default="yearly", index=True)
    license_model: Mapped[str] = mapped_column(String(15), default="per_license")
    seat_count: Mapped[int | None] = mapped_column(Integer)
    cost_per_user: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    total_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    renewal_date: Mapped[date | None] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(15), default="active", index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)

    company: Mapped[Company | None] = relationship()
    provider: Mapped[Vendor | None] = relationship()
