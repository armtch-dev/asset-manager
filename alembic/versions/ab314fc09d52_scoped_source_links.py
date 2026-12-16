"""Add empty scoped source links; legacy records have no verified organization mapping."""

import sqlalchemy as sa

from alembic import op

revision = "ab314fc09d52"
down_revision = "7c93f2a41b08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "source_link",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "integration_id", sa.Integer(), sa.ForeignKey("integration.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("organization_id", sa.String(100), nullable=False),
        sa.Column("resource_kind", sa.String(20), nullable=False),
        sa.Column("external_id", sa.String(100), nullable=False),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("asset.id"), index=True),
        sa.Column("person_id", sa.Integer(), sa.ForeignKey("person.id"), index=True),
        sa.Column("location_id", sa.Integer(), sa.ForeignKey("location.id"), index=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "integration_id", "organization_id", "resource_kind", "external_id",
            name="uq_source_link_upstream",
        ),
        sa.CheckConstraint(
            "trim(organization_id) <> '' AND trim(external_id) <> ''",
            name="ck_source_link_identity",
        ),
        sa.CheckConstraint(
            "(resource_kind IN ('system', 'device', 'accessory') AND asset_id IS NOT NULL "
            "AND person_id IS NULL AND location_id IS NULL) OR "
            "(resource_kind = 'user' AND person_id IS NOT NULL "
            "AND asset_id IS NULL AND location_id IS NULL) OR "
            "(resource_kind = 'location' AND location_id IS NOT NULL "
            "AND asset_id IS NULL AND person_id IS NULL)",
            name="ck_source_link_target",
        ),
    )


def downgrade() -> None:
    op.drop_table("source_link")
