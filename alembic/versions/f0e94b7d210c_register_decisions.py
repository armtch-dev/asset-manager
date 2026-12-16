"""Store the current register decision for each scoped field."""

import sqlalchemy as sa

from alembic import op

revision = "f0e94b7d210c"
down_revision = "ab314fc09d52"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "register_decision",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "integration_id", sa.Integer(), sa.ForeignKey("integration.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("organization_id", sa.String(100), nullable=False),
        sa.Column("resource_kind", sa.String(20), nullable=False),
        sa.Column("external_id", sa.String(100), nullable=False),
        sa.Column("field", sa.String(100), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("target_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "integration_id", "organization_id", "resource_kind", "external_id", "field",
            name="uq_register_decision_field",
        ),
        sa.CheckConstraint(
            "resource_kind IN ('device', 'accessory', 'location')",
            name="ck_register_decision_kind",
        ),
        sa.CheckConstraint(
            "action IN ('accepted', 'rejected', 'ignored', 'pinned', 'reset', "
            "'linked', 'unlinked', 'imported')",
            name="ck_register_decision_action",
        ),
        sa.CheckConstraint("length(fingerprint) = 64", name="ck_register_decision_fingerprint"),
    )


def downgrade() -> None:
    op.drop_table("register_decision")
