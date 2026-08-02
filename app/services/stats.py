from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import Asset, AuditLog, Category, License, utcnow

EXPIRY_WINDOW_DAYS = 90
RECENT_ACTIVITY_LIMIT = 15
EOL_FORECAST_YEARS = 5


def dashboard_stats(db: Session) -> dict:
    today = datetime.now(UTC).date()
    horizon = today + timedelta(days=EXPIRY_WINDOW_DAYS)
    live = Asset.deleted_at.is_(None)

    def asset_count(*conditions) -> int:
        return db.scalar(select(func.count(Asset.id)).where(live, *conditions)) or 0

    # Warranty/EOL stats are "needs replacement attention" numbers: assets whose
    # lifecycle already ended (retired/disposed) never contribute to them.
    lifecycle_active = Asset.status.notin_(("retired", "disposed"))

    expiring = asset_count(
        lifecycle_active,
        or_(
            Asset.warranty_expires.between(today, horizon),
            Asset.end_of_life_date.between(today, horizon),
        ),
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

    current_year = utcnow().year
    years = range(current_year, current_year + EOL_FORECAST_YEARS)
    eol_by_year = [
        {
            "year": year,
            "count": asset_count(
                lifecycle_active,
                Asset.end_of_life_date.between(date(year, 1, 1), date(year, 12, 31)),
            ),
        }
        for year in years
    ]
    eol_overdue = asset_count(
        lifecycle_active, Asset.end_of_life_date < date(current_year, 1, 1)
    )
    # Attention number: lifecycle-active devices whose EOL date has already passed.
    past_eol = asset_count(lifecycle_active, Asset.end_of_life_date < today)

    return {
        "assets": {
            "total": asset_count(),
            "assigned": asset_count(Asset.status == "assigned"),
            "in_stock": asset_count(Asset.status == "in_stock"),
            "in_repair": asset_count(Asset.status == "in_repair"),
            "retired": asset_count(Asset.status == "retired"),
            "expiring_within_90_days": expiring,
            "past_end_of_life": past_eol,
        },
        "license_renewals_within_90_days": renewals,
        "assets_by_category": [{"name": name, "count": count} for name, count in by_category],
        "end_of_life_by_year": eol_by_year,
        "end_of_life_overdue": eol_overdue,
        "recent_activity": list(recent),
    }
