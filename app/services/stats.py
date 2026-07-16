from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import Asset, AuditLog, Category, License

EXPIRY_WINDOW_DAYS = 60
RECENT_ACTIVITY_LIMIT = 15


def dashboard_stats(db: Session) -> dict:
    today = datetime.now(UTC).date()
    horizon = today + timedelta(days=EXPIRY_WINDOW_DAYS)
    live = Asset.deleted_at.is_(None)

    def asset_count(*conditions) -> int:
        return db.scalar(select(func.count(Asset.id)).where(live, *conditions)) or 0

    expiring = asset_count(
        or_(
            Asset.warranty_expires.between(today, horizon),
            Asset.end_of_life_date.between(today, horizon),
        )
    )
    renewals = db.scalar(
        select(func.count(License.id)).where(
            License.deleted_at.is_(None),
            License.status == "active",
            License.renewal_date.between(today, horizon),
        )
    ) or 0
    by_category = db.execute(
        select(Category.name, func.count(Asset.id))
        .join(Asset, Asset.category_id == Category.id)
        .where(live)
        .group_by(Category.name)
        .order_by(func.count(Asset.id).desc())
    ).all()
    recent = db.scalars(
        select(AuditLog).order_by(AuditLog.id.desc()).limit(RECENT_ACTIVITY_LIMIT)
    ).all()

    return {
        "assets": {
            "total": asset_count(),
            "assigned": asset_count(Asset.status == "assigned"),
            "in_stock": asset_count(Asset.status == "in_stock"),
            "in_repair": asset_count(Asset.status == "in_repair"),
            "expiring_within_60_days": expiring,
        },
        "license_renewals_within_60_days": renewals,
        "assets_by_category": [{"name": name, "count": count} for name, count in by_category],
        "recent_activity": list(recent),
    }
