"""Store authoritative TOTP login challenges and attempt budgets."""

import sqlalchemy as sa

from alembic import op

revision = "5c9e2f7b0d31"
down_revision = "4b8d1e6a9c20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("totp_challenge", sa.String(64), nullable=True))
    op.add_column("user", sa.Column("totp_challenge_expires_at",
                                   sa.DateTime(timezone=True), nullable=True))
    op.add_column("user", sa.Column("totp_attempts", sa.Integer(),
                                   nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch_op:
        batch_op.drop_column("totp_attempts")
        batch_op.drop_column("totp_challenge_expires_at")
        batch_op.drop_column("totp_challenge")
