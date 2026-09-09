"""Enforce one open assignment per asset without changing assignment history."""
import sqlalchemy as sa

from alembic import op

revision = "4b8d1e6a9c20"
down_revision = "3a9f2c4d8b1e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not op.get_context().as_sql:
        duplicates = op.get_bind().execute(sa.text(
            "SELECT asset_id FROM assignment WHERE returned_at IS NULL "
            "GROUP BY asset_id HAVING COUNT(*) > 1 ORDER BY asset_id"
        )).scalars().all()
        if duplicates:
            raise RuntimeError(
                f"Multiple open assignments for asset IDs {duplicates}. "
                "Return the incorrect assignments before retrying this migration."
            )
    op.create_index(
        "uq_assignment_open_asset", "assignment", ["asset_id"], unique=True,
        sqlite_where=sa.text("returned_at IS NULL"),
        postgresql_where=sa.text("returned_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_assignment_open_asset", table_name="assignment")
