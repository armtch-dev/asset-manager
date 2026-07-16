from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import AuditLog
from app.services.auth import Actor


def json_safe(value: object) -> object:
    if isinstance(value, datetime | date | Decimal):
        return str(value)
    return value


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
