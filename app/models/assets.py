from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, utcnow
from app.models.lookups import Category, Company, Location, Vendor
from app.models.people import Person


class Asset(TimestampMixin, Base):
    __tablename__ = "asset"
    __table_args__ = (UniqueConstraint("source", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_tag: Mapped[str] = mapped_column(String(50), unique=True)
    serial_number: Mapped[str | None] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    category_id: Mapped[int] = mapped_column(ForeignKey("category.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="in_stock", index=True)
    condition: Mapped[str | None] = mapped_column(String(20), index=True)
    brand: Mapped[str | None] = mapped_column(String(100))
    model: Mapped[str | None] = mapped_column(String(150))
    purchase_date: Mapped[date | None] = mapped_column(Date)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    warranty_expires: Mapped[date | None] = mapped_column(Date, index=True)
    end_of_life_date: Mapped[date | None] = mapped_column(Date, index=True)
    vendor_id: Mapped[int | None] = mapped_column(ForeignKey("vendor.id"), index=True)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"), index=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id"), index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    custom_fields: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(20), default="manual")
    external_id: Mapped[str | None] = mapped_column(String(100))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)

    category: Mapped[Category] = relationship()
    vendor: Mapped[Vendor | None] = relationship()
    location: Mapped[Location | None] = relationship()
    company: Mapped[Company | None] = relationship()
    computer_detail: Mapped["ComputerDetail | None"] = relationship(
        back_populates="asset", uselist=False, cascade="all, delete-orphan"
    )
    assignments: Mapped[list["Assignment"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan", order_by="Assignment.assigned_at.desc()"
    )
    _current_assignment: Mapped["Assignment | None"] = relationship(
        primaryjoin="and_(Asset.id == Assignment.asset_id, Assignment.returned_at.is_(None))",
        viewonly=True, uselist=False,
    )

    @property
    def open_assignment(self) -> "Assignment | None":
        # List/export loads one current assignment; detail/mutations retain full history.
        if "assignments" not in self.__dict__ and "_current_assignment" in self.__dict__:
            return self._current_assignment
        return next((a for a in self.assignments if a.returned_at is None), None)


class ComputerDetail(TimestampMixin, Base):
    __tablename__ = "computer_detail"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), unique=True)
    hostname: Mapped[str | None] = mapped_column(String(150))
    os: Mapped[str | None] = mapped_column(String(100))
    os_version: Mapped[str | None] = mapped_column(String(100))
    cpu: Mapped[str | None] = mapped_column(String(150))
    memory_gb: Mapped[float | None] = mapped_column()
    storage_gb: Mapped[float | None] = mapped_column()
    mac_addresses: Mapped[list] = mapped_column(JSON, default=list)
    agent_version: Mapped[str | None] = mapped_column(String(50))
    last_contact_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    fleet: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    asset: Mapped[Asset] = relationship(back_populates="computer_detail")


class Assignment(TimestampMixin, Base):
    __tablename__ = "assignment"
    # Composites serve both the FK lookup and the open-assignment filter
    # (`returned_at IS NULL`) used by every assign/return and list render.
    __table_args__ = (
        Index("uq_assignment_open_asset", "asset_id", unique=True,
              sqlite_where=text("returned_at IS NULL"),
              postgresql_where=text("returned_at IS NULL")),
        Index("ix_assignment_asset_id_returned_at", "asset_id", "returned_at"),
        Index("ix_assignment_person_id_returned_at", "person_id", "returned_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"))
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"))
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_by: Mapped[str | None] = mapped_column(String(200))
    note: Mapped[str | None] = mapped_column(Text)

    asset: Mapped[Asset] = relationship(back_populates="assignments")
    person: Mapped[Person] = relationship()
