"""Read-only equipment recovery, paged by inactive holder rather than asset."""

from datetime import datetime

from pydantic import BaseModel, Field, computed_field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Asset, Assignment, ComputerDetail, Person, as_utc


class RecoveryAsset(BaseModel):
    asset_id: int
    asset_tag: str
    name: str
    last_contact_at: datetime | None


class RecoveryHolder(BaseModel):
    person_id: int
    full_name: str
    email: str
    assets: list[RecoveryAsset] = Field(default_factory=list)

    @computed_field
    @property
    def asset_count(self) -> int:
        return len(self.assets)


def list_recovery(
    db: Session, *, page: int = 1, per_page: int = 50
) -> tuple[list[RecoveryHolder], int]:
    equipment = (
        select(Assignment.person_id, Asset.id.label("asset_id"), Asset.asset_tag, Asset.name)
        .join(Asset, Asset.id == Assignment.asset_id)
        .where(Assignment.returned_at.is_(None), Asset.deleted_at.is_(None))
        .subquery()
    )
    holders = select(Person.id, Person.full_name, Person.email).where(
        Person.is_active.is_(False), Person.id.in_(select(equipment.c.person_id))
    )
    total = db.scalar(select(func.count()).select_from(holders.subquery())) or 0
    batch = (
        holders.order_by(Person.full_name, Person.id)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .subquery()
    )
    rows = (
        select(batch.c.full_name, batch.c.email, equipment, ComputerDetail.last_contact_at)
        .join_from(batch, equipment, batch.c.id == equipment.c.person_id)
        .outerjoin(ComputerDetail, ComputerDetail.asset_id == equipment.c.asset_id)
        .order_by(batch.c.full_name, batch.c.id, equipment.c.asset_tag)
    )
    result: list[RecoveryHolder] = []
    for row in db.execute(rows):
        if not result or result[-1].person_id != row.person_id:
            result.append(RecoveryHolder(
                person_id=row.person_id, full_name=row.full_name, email=row.email
            ))
        result[-1].assets.append(RecoveryAsset(
            asset_id=row.asset_id, asset_tag=row.asset_tag, name=row.name,
            last_contact_at=as_utc(row.last_contact_at),
        ))
    return result, total
