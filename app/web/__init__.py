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

BASE_DIR = Path(__file__).resolve().parent.parent.parent

RENEWAL_WARN_DAYS = 60


def app_version() -> str:
    version_file = BASE_DIR / "VERSION"
    return version_file.read_text().strip() if version_file.exists() else "0.0.0"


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
)
templates.env.filters.update(
    timeago=timeago,
    dateformat=dateformat,
    money=money,
    humanize=humanize,
)
