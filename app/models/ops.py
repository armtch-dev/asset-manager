from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, utcnow


class Integration(TimestampMixin, Base):
    __tablename__ = "integration"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(20))  # jumpcloud | intune
    name: Mapped[str] = mapped_column(String(100), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    settings_encrypted: Mapped[str] = mapped_column(Text, default="")
    sync_interval_minutes: Mapped[int] = mapped_column(Integer, default=360)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_status: Mapped[str | None] = mapped_column(String(20))

    runs: Mapped[list["SyncRun"]] = relationship(
        back_populates="integration",
        cascade="all, delete-orphan",
        order_by="SyncRun.started_at.desc()",
    )


class SyncRun(Base):
    __tablename__ = "sync_run"
    __table_args__ = (
        # One in-flight run per integration: a scheduler tick can never start a
        # second sync while an API-triggered run of the same integration is
        # still executing (enforced at the DB level, race-proof).
        Index(
            "uq_sync_run_running_integration",
            "integration_id",
            unique=True,
            sqlite_where=text("status = 'running'"),
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("integration.id"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(15), default="running")  # running|success|error
    created_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    log: Mapped[str] = mapped_column(Text, default="")

    integration: Mapped[Integration] = relationship(back_populates="runs")


class AuditLog(Base):
    __tablename__ = "audit_log"
    # audit_log grows without bound (one row per mutation and per sync run);
    # every entity-history view filters on (entity_type, entity_id).
    __table_args__ = (Index("ix_audit_log_entity_type_entity_id", "entity_type", "entity_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(30))  # create|update|delete|assign|return|sync|login
    entity_type: Mapped[str] = mapped_column(String(30))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    diff: Mapped[dict] = mapped_column(JSON, default=dict)
