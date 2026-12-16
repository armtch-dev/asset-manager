"""Store optional, structured sync run summaries alongside existing diagnostics."""

import sqlalchemy as sa

from alembic import op

revision = "7c93f2a41b08"
down_revision = "6d0f3a8c1e42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sync_run", sa.Column("summary", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("sync_run", "summary")
