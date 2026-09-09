from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Integer, and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.models import Asset, AuditLog, Category, License, utcnow

EXPIRY_WINDOW_DAYS = 90
RECENT_ACTIVITY_LIMIT = 15
EOL_FORECAST_YEARS = 5


def _year_expression(db: Session):
    """Year-of-a-Date expression for the active dialect.

    SQLite has no EXTRACT(); strftime('%Y', ...) is its equivalent. Grouping by
    the integer year lets one query replace the old per-year COUNT loop. The
    dialect comes from the session's own bind, so it is correct under the test
    fixtures' SQLite or Postgres engine as well as the app engine.
    """
    if db.get_bind().dialect.name == "sqlite":
        return func.cast(func.strftime("%Y", Asset.end_of_life_date), Integer)
    return func.extract("year", Asset.end_of_life_date)


def asset_attention_filter(attention: str, today: date | None = None):
    today = today or utcnow().date()
    dates = (Asset.end_of_life_date < today if attention == "past_eol" else or_(
        Asset.warranty_expires.between(today, today + timedelta(days=EXPIRY_WINDOW_DAYS)),
        Asset.end_of_life_date.between(today, today + timedelta(days=EXPIRY_WINDOW_DAYS)),
    ))
    return and_(Asset.deleted_at.is_(None), Asset.status.notin_(("retired", "disposed")), dates)


def license_renewal_filter(today: date | None = None):
    today = today or utcnow().date()
    return and_(License.deleted_at.is_(None), License.status == "active",
                License.renewal_date.between(today, today + timedelta(days=EXPIRY_WINDOW_DAYS)))


def dashboard_stats(db: Session) -> dict:
    today = datetime.now(UTC).date()
    live = Asset.deleted_at.is_(None)

    # Warranty/EOL stats are "needs replacement attention" numbers: assets whose
    # lifecycle already ended (retired/disposed) never contribute to them.
    lifecycle_active = Asset.status.notin_(("retired", "disposed"))

    expiring = db.scalar(
        select(func.count(Asset.id)).where(asset_attention_filter("expiring", today))
    ) or 0
    renewals = db.scalar(
        select(func.count(License.id)).where(license_renewal_filter(today))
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

    # One GROUP BY replaces the five per-status COUNTs; total is their sum
    # (every live asset has a status, so nothing is missed).
    status_counts = dict(
        db.execute(
            select(Asset.status, func.count(Asset.id)).where(live).group_by(Asset.status)
        ).all()
    )

    # One GROUP BY year replaces the 5-iteration EOL loop; conditional sums in
    # the same pass give the overdue/past numbers without extra queries.
    current_year = utcnow().year
    years = range(current_year, current_year + EOL_FORECAST_YEARS)
    year_expr = _year_expression(db)
    eol_rows = db.execute(
        select(
            year_expr,
            func.count(Asset.id),
            func.sum(case((Asset.end_of_life_date < date(current_year, 1, 1), 1), else_=0)),
            func.sum(case((Asset.end_of_life_date < today, 1), else_=0)),
        )
        .where(live, lifecycle_active, Asset.end_of_life_date.is_not(None))
        .group_by(year_expr)
    ).all()
    eol_by_year = {
        int(year): {"count": count, "overdue": overdue or 0, "past": past or 0}
        for year, count, overdue, past in eol_rows
        if year is not None
    }
    eol_overdue = sum(row["overdue"] for row in eol_by_year.values())
    past_eol = sum(row["past"] for row in eol_by_year.values())

    return {
        "assets": {
            "total": sum(status_counts.values()),
            "assigned": status_counts.get("assigned", 0),
            "in_stock": status_counts.get("in_stock", 0),
            "in_repair": status_counts.get("in_repair", 0),
            "retired": status_counts.get("retired", 0),
            "expiring_within_90_days": expiring,
            "past_end_of_life": past_eol,
        },
        "license_renewals_within_90_days": renewals,
        "assets_by_category": [{"name": name, "count": count} for name, count in by_category],
        "end_of_life_by_year": [
            {"year": year, "count": eol_by_year.get(year, {}).get("count", 0)}
            for year in years
        ],
        "end_of_life_overdue": eol_overdue,
        "recent_activity": list(recent),
    }
