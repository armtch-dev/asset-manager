from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    Asset,
    AuditLog,
    Integration,
    License,
    OAuthClient,
    Person,
    User,
    Webhook,
)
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


#: How an audited entity type turns into a human label and (optionally) a link.
#: Rows are fetched by primary key only — soft-deleted rows still resolve, so
#: history for a deleted asset keeps naming it instead of falling back to "#9".
_ENTITY_SOURCES: dict[str, tuple[Any, Callable[[Any], str], str]] = {
    "asset": (Asset, lambda row: f"{row.asset_tag} · {row.name}", "/assets/{id}"),
    "person": (Person, lambda row: row.full_name, "/people/{id}"),
    "license": (License, lambda row: row.software_name, "/licenses/{id}"),
    "integration": (Integration, lambda row: row.name, "/integrations"),
    "webhook": (Webhook, lambda row: row.name, "/admin?tab=webhooks"),
    "user": (User, lambda row: row.full_name or row.email, "/admin?tab=users"),
    # A grant is audited against its OAuth client; the row lives under Connected
    # apps in the API tokens tab.
    "oauth_grant": (OAuthClient, lambda row: row.client_name, "/admin?tab=tokens"),
}


def _fallback_label(entity_type: str, entity_id: int) -> dict:
    return {"label": f"{entity_type.replace('_', ' ').title()} #{entity_id}", "url": None}


def entity_labels(db: Session, entries: list[AuditLog]) -> dict[tuple[str, int], dict]:
    """Resolve audit entries to display labels: (entity_type, entity_id) -> label/url.

    One ``IN`` query per entity type present in ``entries`` (never per row).
    Entity types without a resolver, and ids whose row is gone, fall back to
    ``"Asset #9"``-style text with no link. Entries with no ``entity_id``
    produce no mapping at all.
    """
    wanted: dict[str, set[int]] = defaultdict(set)
    for entry in entries:
        if entry.entity_id is not None and entry.entity_type in _ENTITY_SOURCES:
            wanted[entry.entity_type].add(entry.entity_id)

    labels: dict[tuple[str, int], dict] = {}
    for entity_type, ids in wanted.items():
        model, label_of, url_template = _ENTITY_SOURCES[entity_type]
        for row in db.scalars(select(model).where(model.id.in_(ids))):
            labels[(entity_type, row.id)] = {
                "label": label_of(row) or f"{entity_type.title()} #{row.id}",
                "url": url_template.format(id=row.id),
            }

    for entry in entries:
        if entry.entity_id is None:
            continue
        key = (entry.entity_type, entry.entity_id)
        if key not in labels:
            labels[key] = _fallback_label(entry.entity_type, entry.entity_id)
    return labels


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
