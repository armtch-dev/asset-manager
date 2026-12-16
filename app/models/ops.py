from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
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


class SourceLink(TimestampMixin, Base):
    """Scoped upstream identity. Legacy sync still reads source/external_id only."""

    __tablename__ = "source_link"
    __table_args__ = (
        UniqueConstraint(
            "integration_id", "organization_id", "resource_kind", "external_id",
            name="uq_source_link_upstream",
        ),
        CheckConstraint(
            "trim(organization_id) <> '' AND trim(external_id) <> ''",
            name="ck_source_link_identity",
        ),
        CheckConstraint(
            "(resource_kind IN ('system', 'device', 'accessory') AND asset_id IS NOT NULL "
            "AND person_id IS NULL AND location_id IS NULL) OR "
            "(resource_kind = 'user' AND person_id IS NOT NULL "
            "AND asset_id IS NULL AND location_id IS NULL) OR "
            "(resource_kind = 'location' AND location_id IS NOT NULL "
            "AND asset_id IS NULL AND person_id IS NULL)",
            name="ck_source_link_target",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("integration.id", ondelete="CASCADE"))
    organization_id: Mapped[str] = mapped_column(String(100))
    resource_kind: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str] = mapped_column(String(100))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"), index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("person.id"), index=True)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"), index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RegisterDecision(TimestampMixin, Base):
    """Current field decision only; reasons and history belong in AuditLog."""

    __tablename__ = "register_decision"
    __table_args__ = (
        UniqueConstraint(
            "integration_id", "organization_id", "resource_kind", "external_id", "field",
            name="uq_register_decision_field",
        ),
        CheckConstraint(
            "resource_kind IN ('device', 'accessory', 'location')",
            name="ck_register_decision_kind",
        ),
        CheckConstraint(
            "action IN ('accepted', 'rejected', 'ignored', 'pinned', 'reset', "
            "'linked', 'unlinked', 'imported')",
            name="ck_register_decision_action",
        ),
        CheckConstraint("length(fingerprint) = 64", name="ck_register_decision_fingerprint"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("integration.id", ondelete="CASCADE"))
    organization_id: Mapped[str] = mapped_column(String(100))
    resource_kind: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str] = mapped_column(String(100))
    field: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(20))
    fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    target_id: Mapped[int | None] = mapped_column(Integer)  # Audit reference, not a live link.


class IdentityConflict(TimestampMixin, Base):
    __tablename__ = "identity_conflict"
    __table_args__ = (
        UniqueConstraint("integration_id", "group_key", name="uq_identity_conflict_group"),
        CheckConstraint(
            "state IN ('open', 'primary', 'separate', 'closed')",
            name="ck_identity_conflict_state",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("integration.id", ondelete="CASCADE"))
    group_key: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    candidates: Mapped[list[dict]] = mapped_column(JSON)
    reasons: Mapped[list[str]] = mapped_column(JSON)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))
    state: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    primary_id: Mapped[str | None] = mapped_column(String(100))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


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
    summary: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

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
