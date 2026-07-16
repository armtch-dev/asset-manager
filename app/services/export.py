import csv
import io
from collections.abc import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Asset, Assignment, License
from app.services.assets import _assets_query

ASSET_COLUMNS = (
    "asset_tag", "name", "category", "status", "condition", "brand", "model",
    "serial_number", "assignee", "company", "location", "vendor", "purchase_date",
    "cost", "currency", "warranty_expires", "end_of_life_date", "notes",
)

LICENSE_COLUMNS = (
    "software_name", "company", "provider", "billing_cycle", "license_model",
    "seat_count", "cost_per_user", "total_cost", "currency", "renewal_date",
    "status", "notes",
)


def _csv_line(row: list) -> str:
    buffer = io.StringIO()
    csv.writer(buffer).writerow(["" if value is None else value for value in row])
    return buffer.getvalue()


def assets_csv(db: Session, filters: dict | None = None) -> Iterator[str]:
    yield _csv_line(list(ASSET_COLUMNS))
    stmt = (
        _assets_query(db, filters or {})
        .options(
            selectinload(Asset.category),
            selectinload(Asset.company),
            selectinload(Asset.location),
            selectinload(Asset.vendor),
            selectinload(Asset.assignments).selectinload(Assignment.person),
        )
        .order_by(Asset.asset_tag.asc())
    )
    for asset in db.scalars(stmt):
        open_assignment = asset.open_assignment
        yield _csv_line([
            asset.asset_tag,
            asset.name,
            asset.category.name if asset.category else None,
            asset.status,
            asset.condition,
            asset.brand,
            asset.model,
            asset.serial_number,
            open_assignment.person.full_name if open_assignment else None,
            asset.company.name if asset.company else None,
            asset.location.name if asset.location else None,
            asset.vendor.name if asset.vendor else None,
            asset.purchase_date,
            asset.cost,
            asset.currency,
            asset.warranty_expires,
            asset.end_of_life_date,
            asset.notes,
        ])


def licenses_csv(db: Session) -> Iterator[str]:
    yield _csv_line(list(LICENSE_COLUMNS))
    stmt = (
        select(License)
        .where(License.deleted_at.is_(None))
        .options(selectinload(License.company), selectinload(License.provider))
        .order_by(License.software_name.asc())
    )
    for license in db.scalars(stmt):
        yield _csv_line([
            license.software_name,
            license.company.name if license.company else None,
            license.provider.name if license.provider else None,
            license.billing_cycle,
            license.license_model,
            license.seat_count,
            license.cost_per_user,
            license.total_cost,
            license.currency,
            license.renewal_date,
            license.status,
            license.notes,
        ])
