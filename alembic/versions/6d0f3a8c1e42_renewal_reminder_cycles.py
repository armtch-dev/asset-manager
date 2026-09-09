"""Preserve renewal reminder dedupe separately from pruned delivery history."""

from datetime import date

import sqlalchemy as sa

from alembic import context, op

revision = "6d0f3a8c1e42"
down_revision = "5c9e2f7b0d31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    reminders = op.create_table(
        "license_renewal_reminder",
        sa.Column("license_id", sa.Integer(), sa.ForeignKey("license.id"), primary_key=True),
        sa.Column("renewal_date", sa.Date(), primary_key=True),
        sa.Column("threshold_days", sa.Integer(), primary_key=True),
    )
    if context.is_offline_mode():
        # Python backfill needs live rows; normal online upgrades preserve history.
        return
    deliveries = sa.table("webhook_delivery", sa.column("event", sa.String()),
                          sa.column("payload", sa.JSON()))
    licenses = sa.table("license", sa.column("id", sa.Integer()))
    bind = op.get_bind()
    license_ids = set(bind.execute(sa.select(licenses.c.id)).scalars())
    seen = set()
    for payload in bind.execute(sa.select(deliveries.c.payload).where(
        deliveries.c.event == "license.renewal_due",
    )).scalars():
        data = (payload or {}).get("data") or {}
        try:
            key = (data["license_id"], date.fromisoformat(data["renewal_date"]),
                   data["threshold_days"])
        except (KeyError, TypeError, ValueError):
            continue
        if key[0] not in license_ids or key[2] not in (60, 30, 7) or key in seen:
            continue
        bind.execute(reminders.insert().values(
            license_id=key[0], renewal_date=key[1], threshold_days=key[2],
        ))
        seen.add(key)


def downgrade() -> None:
    op.drop_table("license_renewal_reminder")
