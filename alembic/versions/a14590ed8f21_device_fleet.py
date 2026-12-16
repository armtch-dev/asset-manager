"""Store optional, normalized device observations separately from provider payloads."""

import sqlalchemy as sa

from alembic import op

revision = "a14590ed8f21"
down_revision = "f0e94b7d210c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("computer_detail", sa.Column("fleet", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("computer_detail", "fleet")
