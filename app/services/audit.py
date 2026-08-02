from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditLog
from app.services.auth import Actor


def json_safe(value: object) -> object:
    if isinstance(value, datetime | date | Decimal):
        return str(value)
    return value


def mask_value(value: object) -> str:
    """Redact a secret for display/audit, keeping a short trailing hint."""
    text = str(value)
    if len(text) > 8:
        return "•••" + text[-4:]
    return "•••"


def build_diff(before: dict, after: dict) -> dict:
    changed_before: dict = {}
    changed_after: dict = {}
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if json_safe(old) != json_safe(new):
            changed_before[key] = json_safe(old)
            changed_after[key] = json_safe(new)
    return {"before": changed_before, "after": changed_after}


def write_audit(
    db: Session,
    actor: Actor,
    action: str,
    entity_type: str,
    entity_id: int | None,
    diff: dict | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor=f"{actor.kind}:{actor.label}",
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        diff=diff or {},
    )
    db.add(entry)
    return entry


def list_audit(
    db: Session,
    *,
    entity_type: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> tuple[list[AuditLog], int]:
    """Paginated audit-log listing (newest first), used by the web audit viewer."""
    stmt = select(AuditLog)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    stmt = stmt.order_by(AuditLog.id.desc()).offset((page - 1) * per_page).limit(per_page)
    return list(db.scalars(stmt).all()), total
