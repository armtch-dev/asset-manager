"""Provider-agnostic sync engine.

One implementation for every connector. The sync is one-way (pull) and
non-destructive:

- People upsert by ``(source, external_id)``, falling back to email (adopting
  the manual record). Only ``full_name``/``department``/``is_active`` are
  refreshed.
- Assets upsert by ``(source, external_id)``, falling back to serial number
  (adopting the manual record). Synced fields (``name``/``brand``/``model`` and
  the ``computer_detail`` row) refresh on every run; manual fields (cost,
  purchase date, EOL, assignment, status after creation, location, company,
  attachments, notes, custom fields) are never touched — except the
  ``custom_fields`` keys this engine owns (``missing_upstream`` and
  ``synced_category_hint``). The category is set from the connector hint on
  create and corrected on update only when the user demonstrably never chose
  the current category (see ``_maybe_correct_category``).
- Devices that disappear upstream are flagged, never deleted.

``run_sync`` executes synchronously in the caller's session; the API layer uses
``create_run`` + ``execute_run`` so the run id can be returned immediately (202)
while execution happens in a background task with its own session.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.integrations import CONNECTORS, ExternalDevice, ExternalUser, decrypt_settings
from app.models import (
    Asset,
    Category,
    ComputerDetail,
    Integration,
    Person,
    SyncRun,
    utcnow,
)
from app.services.assets import next_asset_tag
from app.services.audit import write_audit
from app.services.auth import Actor
from app.services.webhooks import emit

logger = logging.getLogger(__name__)

MISSING_UPSTREAM_FLAG = "missing_upstream"
SYNCED_HINT_FIELD = "synced_category_hint"

#: Hints whose auto-created categories count as computers; anything else
#: ("Mobile Phone", "Tablet", ...) auto-creates with ``is_computer=False``.
COMPUTER_HINTS = ("Laptop", "Desktop", "Server")

_SYSTEM_ACTOR = Actor(kind="system", id=0, label="sync", role="admin")


def create_run(db: Session, integration: Integration) -> SyncRun:
    """Create (and commit) a SyncRun row in ``running`` state."""
    run = SyncRun(integration_id=integration.id, status="running")
    db.add(run)
    db.commit()
    return run


def execute_run(run_id: int) -> None:
    """Execute a previously created run in its own DB session.

    Entry point for FastAPI BackgroundTasks and the scheduler; never raises.
    """
    with get_session_factory()() as db:
        run = db.get(SyncRun, run_id)
        if run is None:
            logger.warning("Sync run %s not found; skipping execution", run_id)
            return
        integration = db.get(Integration, run.integration_id)
        if integration is None:
            logger.warning("Integration for sync run %s not found", run_id)
            return
        _execute(db, integration, run)


def run_sync(db: Session, integration: Integration) -> SyncRun:
    """Create and synchronously execute a sync run. Never raises."""
    run = create_run(db, integration)
    _execute(db, integration, run)
    return run


def _execute(db: Session, integration: Integration, run: SyncRun) -> None:
    lines: list[str] = []
    try:
        connector = CONNECTORS.get(integration.provider)
        if connector is None:
            raise RuntimeError(f"No connector registered for provider {integration.provider!r}.")
        settings = decrypt_settings(integration.settings_encrypted)
        for user in connector.fetch_users(settings):
            _upsert_person(db, integration.provider, user, run, lines)
        seen: set[str] = set()
        for device in connector.fetch_devices(settings):
            seen.add(device.external_id)
            _upsert_asset(db, integration.provider, device, run, lines)
        # Optional connector extension (see app.integrations.base.Connector):
        # surface non-fatal fetch warnings in the run log.
        for warning in getattr(connector, "pop_warnings", lambda: [])():
            lines.append(f"warning: {warning}")
        _reconcile_missing(db, integration.provider, seen, run, lines)
        run.status = "success"
    except Exception as exc:  # noqa: BLE001 - a failed sync must never crash the app
        db.rollback()  # discard any partially-flushed state from this run
        run.status = "error"
        run.error_count += 1
        lines.append(f"error: {exc}")
        logger.exception("Sync run %s for integration %s failed", run.id, integration.id)
    run.finished_at = utcnow()
    run.log = "\n".join(lines)
    integration.last_sync_at = run.finished_at
    integration.last_sync_status = run.status
    write_audit(
        db,
        _SYSTEM_ACTOR,
        "sync",
        "integration",
        integration.id,
        {
            "sync_run_id": run.id,
            "status": run.status,
            "created": run.created_count,
            "updated": run.updated_count,
            "skipped": run.skipped_count,
            "errors": run.error_count,
        },
    )
    db.commit()
    emit(
        "sync.completed" if run.status == "success" else "sync.failed",
        {
            "integration_id": integration.id,
            "integration_name": integration.name,
            "provider": integration.provider,
            "sync_run_id": run.id,
            "status": run.status,
            "created": run.created_count,
            "updated": run.updated_count,
            "skipped": run.skipped_count,
            "errors": run.error_count,
        },
    )


# --- People -------------------------------------------------------------------


def _upsert_person(
    db: Session, provider: str, ext: ExternalUser, run: SyncRun, lines: list[str]
) -> None:
    if not ext.email:
        run.skipped_count += 1
        lines.append(f"user {ext.external_id} skipped (no email)")
        return
    person = db.scalar(
        select(Person).where(Person.source == provider, Person.external_id == ext.external_id)
    )
    changed = False
    if person is None:
        person = db.scalar(select(Person).where(func.lower(Person.email) == ext.email.lower()))
        if person is not None:  # adopt the manual record
            person.source = provider
            person.external_id = ext.external_id
            changed = True
            lines.append(f"person {person.email} linked by email")
    if person is None:
        person = Person(
            full_name=ext.full_name,
            email=ext.email,
            department=ext.department,
            is_active=ext.is_active,
            source=provider,
            external_id=ext.external_id,
        )
        db.add(person)
        db.flush()
        run.created_count += 1
        lines.append(f"person {person.email} created")
        return
    changed |= _apply(person, "full_name", ext.full_name)
    changed |= _apply(person, "department", ext.department)
    changed |= _apply(person, "is_active", ext.is_active)
    if changed:
        run.updated_count += 1
        lines.append(f"person {person.email} updated")
    else:
        run.skipped_count += 1


# --- Assets ---------------------------------------------------------------------


def _upsert_asset(
    db: Session, provider: str, device: ExternalDevice, run: SyncRun, lines: list[str]
) -> None:
    asset = db.scalar(
        select(Asset).where(Asset.source == provider, Asset.external_id == device.external_id)
    )
    created = False
    changed = False
    if asset is None and device.serial_number:
        asset = db.scalar(select(Asset).where(Asset.serial_number == device.serial_number))
        if asset is not None:  # adopt the manual record instead of duplicating it
            asset.source = provider
            asset.external_id = device.external_id
            changed = True
            lines.append(f"asset {asset.asset_tag} linked by serial")
    hint = device.category_hint or "Laptop"
    if asset is None:
        category = _get_or_create_category(db, hint, lines)
        asset = Asset(
            asset_tag=next_asset_tag(db),
            serial_number=device.serial_number,
            name=device.name or device.hostname or device.external_id,
            category_id=category.id,
            status="in_stock",
            brand=device.brand,
            model=device.model,
            source=provider,
            external_id=device.external_id,
        )
        db.add(asset)
        db.flush()
        created = True
        lines.append(f"asset {asset.asset_tag} created")
    if not created:
        changed |= _maybe_correct_category(db, asset, hint, lines)
    # Record the hint that drove categorization on every synced create/update so
    # later runs can tell "user never touched the category" from a manual move.
    if (asset.custom_fields or {}).get(SYNCED_HINT_FIELD) != hint:
        asset.custom_fields = {**(asset.custom_fields or {}), SYNCED_HINT_FIELD: hint}
        changed = True
    # Refresh synced fields only; empty upstream values never wipe manual data.
    if device.name:
        changed |= _apply(asset, "name", device.name)
    if device.brand:
        changed |= _apply(asset, "brand", device.brand)
    if device.model:
        changed |= _apply(asset, "model", device.model)
    if MISSING_UPSTREAM_FLAG in (asset.custom_fields or {}):
        fields = dict(asset.custom_fields)
        fields.pop(MISSING_UPSTREAM_FLAG)
        asset.custom_fields = fields
        changed = True
        lines.append(f"asset {asset.asset_tag} present upstream again")
    changed |= _upsert_detail(db, asset, device)
    if created:
        run.created_count += 1
    elif changed:
        run.updated_count += 1
        lines.append(f"asset {asset.asset_tag} updated")
    else:
        run.skipped_count += 1


def _upsert_detail(db: Session, asset: Asset, device: ExternalDevice) -> bool:
    detail = asset.computer_detail
    changed = False
    if detail is None:
        detail = ComputerDetail(asset=asset)
        db.add(detail)
        changed = True
    for attr, value in (
        ("hostname", device.hostname),
        ("os", device.os),
        ("os_version", device.os_version),
        ("cpu", device.cpu),
        ("memory_gb", device.memory_gb),
        ("storage_gb", device.storage_gb),
        ("mac_addresses", device.mac_addresses),
        ("agent_version", device.agent_version),
        ("raw", device.raw),
    ):
        changed |= _apply(detail, attr, value)
    if not _same_datetime(detail.last_contact_at, device.last_contact_at):
        detail.last_contact_at = device.last_contact_at
        changed = True
    return changed


def _maybe_correct_category(db: Session, asset: Asset, hint: str, lines: list[str]) -> bool:
    """Recategorize an already-synced asset when its hint changes — conservatively.

    Only two cases may move an asset (both mean the user never chose the
    current category themselves):

    1. A stored ``synced_category_hint`` exists and the current category still
       equals it — the category is whatever a previous sync set.
    2. No stored hint exists (synced before hints were recorded), the asset
       sits in "Laptop"/"Desktop" and the new hint is "Mobile Phone"/"Tablet" —
       the targeted migration for phones/tablets mis-created as computers.

    Anything else (manual/adopted assets, user overrides) is never touched.
    """
    current = db.get(Category, asset.category_id)
    current_name = current.name if current is not None else None
    if current_name == hint:
        return False
    stored_hint = (asset.custom_fields or {}).get(SYNCED_HINT_FIELD)
    if stored_hint is not None:
        allowed = current_name == stored_hint
    else:
        allowed = current_name in ("Laptop", "Desktop") and hint in ("Mobile Phone", "Tablet")
    if not allowed:
        return False
    asset.category_id = _get_or_create_category(db, hint, lines).id
    lines.append(f"asset {asset.asset_tag} category corrected to {hint}")
    return True


def _get_or_create_category(db: Session, name: str, lines: list[str]) -> Category:
    category = db.scalar(select(Category).where(Category.name == name))
    if category is None:
        category = Category(name=name, is_computer=name in COMPUTER_HINTS)
        db.add(category)
        db.flush()
        lines.append(f"category {name!r} created")
    return category


def _reconcile_missing(
    db: Session, provider: str, seen: set[str], run: SyncRun, lines: list[str]
) -> None:
    """Flag assets from this source that this run's upstream no longer reports."""
    for asset in db.scalars(select(Asset).where(Asset.source == provider)):
        if asset.external_id in seen:
            continue
        fields = dict(asset.custom_fields or {})
        if fields.get(MISSING_UPSTREAM_FLAG):
            continue
        fields[MISSING_UPSTREAM_FLAG] = True
        asset.custom_fields = fields
        run.updated_count += 1
        lines.append(f"asset {asset.asset_tag} missing upstream")


# --- Small helpers ---------------------------------------------------------------


def _apply(obj: object, attr: str, value: object) -> bool:
    """Set ``attr`` to ``value``; return True when it actually changed."""
    if getattr(obj, attr) == value:
        return False
    setattr(obj, attr, value)
    return True


def _same_datetime(old: datetime | None, new: datetime | None) -> bool:
    if old is None or new is None:
        return old == new
    if old.tzinfo is None:
        old = old.replace(tzinfo=UTC)  # SQLite round-trips as naive UTC
    if new.tzinfo is None:
        new = new.replace(tzinfo=UTC)
    return old == new
