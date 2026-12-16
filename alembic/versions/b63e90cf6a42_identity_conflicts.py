"""Store duplicate identity groups and their resolution per integration."""

import sqlalchemy as sa

from alembic import op

revision = "b63e90cf6a42"
down_revision = "a14590ed8f21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "identity_conflict",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "integration_id",
            sa.Integer(),
            sa.ForeignKey("integration.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("group_key", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("reasons", sa.JSON(), nullable=False),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("asset.id"), nullable=True),
        sa.Column("state", sa.String(20), nullable=False, server_default="open"),
        sa.Column("primary_id", sa.String(100), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("integration_id", "group_key", name="uq_identity_conflict_group"),
        sa.CheckConstraint(
            "state IN ('open', 'primary', 'separate', 'closed')",
            name="ck_identity_conflict_state",
        ),
    )


def downgrade() -> None:
    op.drop_table("identity_conflict")
