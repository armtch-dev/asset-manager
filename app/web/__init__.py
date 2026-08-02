"""Server-rendered web UI: Jinja2 environment plus shared template helpers.

Route modules live next to this file and import ``templates`` from here;
the assembled router is exposed by ``app.web.routes``.
"""

from datetime import UTC, date, datetime
from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.constants import (
    ASSET_CONDITIONS,
    ASSET_STATUSES,
    BILLING_CYCLES,
    CONTRACT_TYPE_LABELS,
    CONTRACT_TYPES,
    LICENSE_MODELS,
    LICENSE_STATUSES,
    ROLES,
)
from app.services.updates import get_update_status
from app.storage import get_storage_health
from app.version import app_version

BASE_DIR = Path(__file__).resolve().parent.parent.parent

RENEWAL_WARN_DAYS = 90


def _as_aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def timeago(value: datetime | None) -> str:
    """Compact relative time: 'just now', '5m ago', '3h ago', '12d ago', then a date."""
    if value is None:
        return "—"
    value = _as_aware(value)
    seconds = (datetime.now(UTC) - value).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    if seconds < 30 * 86400:
        return f"{int(seconds // 86400)}d ago"
    return dateformat(value)


def dateformat(value: datetime | date | None) -> str:
    if value is None:
        return "—"
    return f"{value:%b} {value.day}, {value.year}"


def money(value: object) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.2f}"


def humanize(value: str | None) -> str:
    """'in_stock' -> 'In Stock'."""
    if not value:
        return "—"
    return value.replace("_", " ").title()


def duration(minutes: int) -> str:
    """Format duration in minutes as human-readable string.

    Examples: 45 -> "45 min", 60 -> "1 hour", 120 -> "2 hours",
    1440 -> "1 day", 2880 -> "2 days"
    """
    if minutes < 60:
        return f"{minutes} min"

    hours = minutes / 60
    if hours == int(hours):
        hours = int(hours)
        return "1 hour" if hours == 1 else f"{hours} hours"

    days = minutes / 1440
    if days == int(days):
        days = int(days)
        return "1 day" if days == 1 else f"{days} days"

    # Fallback for non-standard intervals
    return f"{minutes} min"


templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals.update(
    app_version=app_version(),
    CONTRACT_TYPE_LABELS=CONTRACT_TYPE_LABELS,
    ASSET_STATUSES=ASSET_STATUSES,
    ASSET_CONDITIONS=ASSET_CONDITIONS,
    CONTRACT_TYPES=CONTRACT_TYPES,
    BILLING_CYCLES=BILLING_CYCLES,
    LICENSE_MODELS=LICENSE_MODELS,
    LICENSE_STATUSES=LICENSE_STATUSES,
    ROLES=ROLES,
    RENEWAL_WARN_DAYS=RENEWAL_WARN_DAYS,
    now=lambda: datetime.now(UTC),
    today=lambda: datetime.now(UTC).date(),
    get_update_status=get_update_status,
    get_storage_health=get_storage_health,
)
templates.env.filters.update(
    timeago=timeago,
    dateformat=dateformat,
    money=money,
    humanize=humanize,
    duration=duration,
)
