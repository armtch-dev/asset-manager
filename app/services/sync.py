"""Provider-agnostic sync engine.

One implementation for every connector. The sync is one-way (pull) and
non-destructive:

- People upsert by ``(source, external_id)``, falling back to email (adopting
  the manual record). Only ``full_name``/``department``/``is_active`` are
  refreshed.
- Assets upsert by ``(source, external_id)``, falling back to serial number
  (adopting the manual record). Synced fields (``name``/``brand``/``model`` and
  the ``computer_detail`` row) refresh on every run — except that a stored
  model which refines a coarser upstream one is never rolled back (see
  ``_is_model_refinement``); manual fields (cost,
  purchase date, EOL, assignment, status after creation, location, company,
  attachments, notes, custom fields) are never touched — except the
  ``custom_fields`` keys this engine owns (``missing_upstream`` and
  ``synced_category_hint``). The category is set from the connector hint on
  create and corrected on update only when the user demonstrably never chose
  the current category (see ``_maybe_correct_category``).
- Devices that disappear upstream are flagged, never deleted.
- Upstream device->user bindings (``ExternalDevice.assigned_user_external_id``)
  create assignments — create-only. An assignment is created only when the
  asset has no open assignment and the bound person exists and is active. The
  sync never auto-returns, never reassigns over an open assignment (logged when
  the upstream binding points elsewhere) and never unassigns when the upstream
  binding disappears: offboarding returns are a human decision. Admins can
  detach a single asset from its upstream binding for good with the
  ``assignment_sync_ignored`` custom field (see
  ``ASSIGNMENT_SYNC_IGNORED_FLAG``).

``run_sync`` executes synchronously in the caller's session; the API layer uses
``create_run`` + ``execute_run`` so the run id can be returned immediately (202)
while execution happens in a background task with its own session.

A run that never reaches ``_execute``'s epilogue (the process was killed
mid-sync) would stay ``running`` forever; ``finalize_stale_runs`` sweeps that
debris once at startup — see the scheduler.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime

from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.db import get_session_factory
from app.errors import problem
from app.integrations import CONNECTORS, ExternalDevice, ExternalUser, decrypt_settings
from app.integrations.jumpcloud import (
    APPLE_MDMS_PATH,
    DISK_INFO_PATH,
    INTERFACE_DETAILS_PATH,
    MOUNTS_PATH,
    SYSTEM_INFO_PATH,
    JumpCloudConnector,
)
from app.models import (
    Asset,
    Category,
    ComputerDetail,
    Integration,
    Person,
    SyncRun,
    as_utc,
    utcnow,
)
from app.schemas.common import Email
from app.services import fleet, identity
from app.services.assets import (
    SHARED_DEVICE,
    UNASSIGNABLE_STATUSES,
    apply_assignment,
    next_asset_tag,
)
from app.services.audit import write_audit
from app.services.auth import Actor
from app.services.jumpcloud_scope import local_scope, require_inventory_scope, require_single_feed
from app.services.lookups import invalidate_cache
from app.services.warranty import _SYNCED_PURCHASE_KEYS, _SYNCED_WARRANTY_KEYS
from app.services.webhooks import emit

logger = logging.getLogger(__name__)

MISSING_UPSTREAM_FLAG = "missing_upstream"
SYNCED_HINT_FIELD = "synced_category_hint"

#: Per-asset opt-out from upstream device->user bindings. Set truthy (via
#: ``services.assets.set_assignment_sync_ignored``) the engine leaves this
#: asset's assignment entirely to humans: the binding is skipped even when the
#: asset has no open assignment, so a deliberate manual return/reassignment is
#: not re-created on the next run. Governs assignment only — upserts and the
#: missing-upstream reconcile are unaffected.
ASSIGNMENT_SYNC_IGNORED_FLAG = "assignment_sync_ignored"

#: Hints whose auto-created categories count as computers; anything else
#: ("Mobile Phone", "Tablet", ...) auto-creates with ``is_computer=False``.
COMPUTER_HINTS = ("Laptop", "Desktop", "Server")

_SYSTEM_ACTOR = Actor(kind="system", id=0, label="sync", role="admin")

#: Human-facing provider names for assignment notes ("Synced from JumpCloud
#: device binding"); unknown providers fall back to the raw provider key. This
#: is the single source of truth — the web integrations page builds its labels
#: from provider_label() too.
_PROVIDER_LABELS = {"jumpcloud": "JumpCloud", "intune": "Microsoft Intune"}


def provider_label(provider: str) -> str:
    """Human-facing name for a provider key ("jumpcloud" -> "JumpCloud").

    Shared by the assignment note written here and the web UI's assignment-sync
    control; unknown providers fall back to the raw key.
    """
    return _PROVIDER_LABELS.get(provider, provider)

#: Log line appended to runs finalized by ``finalize_stale_runs``.
INTERRUPTED_LOG_LINE = (
    "error: interrupted — the app process restarted while this run was in progress"
)


def create_run(db: Session, integration: Integration) -> SyncRun:
    """Create (and commit) a SyncRun row in ``running`` state.

    A partial unique index (one ``running`` row per integration) makes the
    overlap check race-proof: the loser of a concurrent create — a scheduler
    tick racing an API-triggered run in another worker — hits the index and
    surfaces as a 409 problem instead of starting a duplicate sync.
    """
    run = SyncRun(integration_id=integration.id, status="running")
    db.add(run)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        problem(
            409, f"Integration {integration.name!r} already has a sync in progress."
        )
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


def finalize_stale_runs(db: Session) -> int:
    """Close out ``running`` runs orphaned by a process that died mid-sync.

    ``_execute`` is the only writer that finalizes a run, so a SIGKILL/restart
    between ``create_run`` and that epilogue leaves the row ``running``
    forever: the integrations UI shows a phantom in-flight sync and
    ``partials/run_row.html`` re-polls every 2s, for every viewer, indefinitely.

    Called once at startup by the scheduler-owning process (see
    ``app.scheduler.start_scheduler``) — at that point no run of this process
    can be in flight, so every ``running`` row is by definition debris.

    The parent integration's ``last_sync_status`` is only downgraded when it
    still reflects this run or something older: a *newer* successful run must
    keep its status (the stale row can be an ancient orphan). ``last_sync_at``
    is never touched — it records the last run that actually finished.

    Deliberately writes no audit entries: the audit log records actor
    mutations, and the per-run ``sync`` entry is written by ``_execute`` on
    completion — which is exactly what never happened here. Returns the number
    of runs finalized; commits.
    """
    runs = db.scalars(select(SyncRun).where(SyncRun.status == "running")).all()
    if not runs:
        return 0
    finished_at = utcnow()
    for run in runs:
        run.status = "error"
        run.finished_at = finished_at
        run.error_count += 1
        run.log = f"{run.log}\n{INTERRUPTED_LOG_LINE}" if run.log else INTERRUPTED_LOG_LINE
        integration = db.get(Integration, run.integration_id)
        if integration is None:
            continue
        last_sync_at = as_utc(integration.last_sync_at)
        started_at = as_utc(run.started_at)
        if last_sync_at is None or started_at is None or last_sync_at <= started_at:
            integration.last_sync_status = "error"
    db.commit()
    return len(runs)


def run_sync(db: Session, integration: Integration) -> SyncRun:
    """Create and synchronously execute a sync run. Never raises."""
    run = create_run(db, integration)
    _execute(db, integration, run)
    return run


def _execute(db: Session, integration: Integration, run: SyncRun) -> None:
    lines: list[str] = []
    summary = None
    if integration.provider == "jumpcloud":
        summary = {
            "quality": "failed", "users": 0, "devices": 0, "assignments": 0, "warnings": 0,
            "modules": {"directory": "unknown", "insights": "unknown",
                        "apple_mdm": "unknown", "bindings": "unknown"},
        }
    try:
        connector = CONNECTORS.get(integration.provider)
        if connector is None:
            raise RuntimeError(f"No connector registered for provider {integration.provider!r}.")
        provider = integration.provider
        if provider == "jumpcloud":
            require_single_feed(db, integration)
            if isinstance(connector, JumpCloudConnector):
                # Registry entries are shared between workers; warnings belong to this run.
                connector = JumpCloudConnector(client=connector.client)
        encrypted = integration.settings_encrypted
        settings = decrypt_settings(encrypted)
        if provider == "jumpcloud":
            require_inventory_scope(db, integration.id, local_scope(settings))
        # Materialize every connector result before the first DB write of the
        # run: SQLite holds the write lock from first flush to commit, and the
        # connectors paginate HTTP lazily — interleaving would block every web
        # mutation for the duration of a slow tenant's sync. Memory cost is
        # ~1-2 KB per row, fine at this scale.
        if summary:
            summary["modules"]["directory"] = "unavailable"
        users = list(connector.fetch_users(settings))
        fleet_run = None
        if isinstance(connector, JumpCloudConnector):
            fleet_run = fleet.due(db, integration.id, settings, connector)
            connector.share_storage = fleet_run
        devices = list(connector.fetch_devices(settings))
        observations = None
        if fleet_run is not None:
            observations = fleet.collect(connector, settings, summary, fleet_run, run.started_at)
        unavailable = getattr(connector, "unavailable", set())
        if summary:
            summary.update(users=len(users), devices=len(devices))
            summary["modules"]["directory"] = "complete"
            for module, prefix in (("insights", "/api/v2/systeminsights/"),
                                   ("apple_mdm", APPLE_MDMS_PATH), ("bindings", "/api/v2/systems/")):
                partial = any(path.startswith(prefix) for path in unavailable)
                if module == "insights" and getattr(connector, "invalid_storage", None):
                    partial = True
                summary["modules"][module] = "partial" if partial else "complete"
        if provider == "jumpcloud":
            # Take the writer lock only after network reads. SQLite ignores FOR UPDATE.
            if db.get_bind().dialect.name == "sqlite":
                db.execute(update(Integration).where(Integration.id == integration.id).values(
                    updated_at=Integration.updated_at
                ))
            db.refresh(integration, with_for_update=True)
            require_single_feed(db, integration)
            require_inventory_scope(db, integration.id, local_scope(settings))
            if integration.settings_encrypted != encrypted:
                problem(409, "JumpCloud settings changed during sync. Retry the sync.")
        # Preload lookup maps once per run and resolve every upsert from them
        # (maintained as rows are created) instead of 2-4 SELECTs per row; the
        # old email fallback in particular was an unindexable lower(email)
        # full-table scan per synced user.
        people = _PersonMaps(db, provider, users)
        assets = _AssetMaps(db, provider, devices)
        seen = {device.external_id for device in devices}
        if provider == "jumpcloud":
            _check_device_coverage(assets, seen)
            identity.reconcile(db, integration, devices, assets, connector, _SYSTEM_ACTOR, lines)
        for user in users:
            _upsert_person(db, provider, user, run, lines, people)
        for device in devices:
            if device.external_id in assets.historical or device.external_id in assets.blocked_ids:
                run.skipped_count += 1
                continue
            _upsert_asset(db, provider, device, run, lines, assets, unavailable,
                          observations=observations)
        # Bindings run after every upsert so both maps are complete: a device
        # can be bound to a user that appears later in the same run.
        for device in devices:
            if device.assigned_user_external_id:
                if provider == "jumpcloud" and settings.get("assets_approvals"):
                    # With local approvals enabled, even a primary user is only a suggestion.
                    continue
                assigned = _sync_assignment(db, provider, device, lines, people, assets)
                if assigned and summary:
                    summary["assignments"] += 1
        if isinstance(connector, JumpCloudConnector):
            for system_id, count in connector.multi_user.items():
                asset = assets.by_external_id.get(system_id)
                if asset and (asset.deleted_at or (asset.custom_fields or {}).get(SHARED_DEVICE)):
                    continue
                label = f"asset #{asset.id} {asset.asset_tag}" if asset else f"system {system_id}"
                lines.append(f"warning: {label} has {count} bound users — no automatic assignment")
            lines.extend(f"info: {message}" for message in connector.info)
        # Optional connector extension (see app.integrations.base.Connector):
        # surface non-fatal fetch warnings in the run log.
        for warning in getattr(connector, "pop_warnings", list)():
            lines.append(f"warning: {warning}")
        _reconcile_missing(db, integration.provider, seen, run, lines)
        if summary:
            summary["warnings"] = sum(line.startswith("warning:") for line in lines)
            summary["quality"] = "partial" if unavailable or summary["warnings"] else "complete"
        db.flush()  # surface constraint failures before recording success
        run.status = "success"
    except Exception as exc:
        db.rollback()  # discard any partially-flushed state from this run
        run.status = "error"
        run.error_count += 1
        run.created_count = run.updated_count = run.skipped_count = 0
        if summary:
            summary.update(quality="failed", assignments=0)
            # Exceptions can contain provider payloads, request URLs or SQL parameters.
            reason = exc.detail if isinstance(exc, HTTPException) else type(exc).__name__
            lines = [f"error: {reason}. No inventory changes applied."]
            logger.error("JumpCloud run %s failed (%s)", run.id, type(exc).__name__)
        else:
            lines.append(f"error: {exc}")
            logger.exception("Sync run %s for integration %s failed", run.id, integration.id)
    run.finished_at = utcnow()
    run.log = "\n".join(lines)
    run.summary = summary
    integration.last_sync_at = run.finished_at
    integration.last_sync_status = run.status
    result = {
        "sync_run_id": run.id, "status": run.status, "created": run.created_count,
        "updated": run.updated_count, "skipped": run.skipped_count, "errors": run.error_count,
    }
    if summary:
        result["summary"] = summary
    write_audit(db, _SYSTEM_ACTOR, "sync", "integration", integration.id, result)
    db.commit()
    emit(
        "sync.completed" if run.status == "success" else "sync.failed",
        {**result, "integration_id": integration.id, "integration_name": integration.name,
         "provider": integration.provider},
    )


# --- People -------------------------------------------------------------------


def _duplicates(values) -> set[str]:
    return {key for key, count in Counter(values).items() if key and count > 1}

class _PersonMaps:
    """Per-run lookup maps: one full-table read replaces per-user SELECTs."""

    def __init__(self, db: Session, provider: str, users=()) -> None:
        self.by_external_id: dict[str, Person] = {}
        self.by_email: dict[str, Person] = {}
        self.observed: set[str] = set()
        self.reserved_emails: set[str] = set()
        query = select(Person)
        if provider == "jumpcloud":
            self.email_validator = TypeAdapter(Email)
            self.reserved_emails = _duplicates(
                user.email.strip().lower() for user in users if isinstance(user.email, str)
            )
            query = query.execution_options(populate_existing=True)
        for person in db.scalars(query):
            if person.source == provider and person.external_id:
                self.by_external_id[person.external_id] = person
            key = person.email.lower()
            if provider == "jumpcloud":
                key = key.strip()
                if key in self.by_email:
                    self.reserved_emails.add(key)
            self.by_email[key] = person


def _upsert_person(
    db: Session, provider: str, ext: ExternalUser, run: SyncRun, lines: list[str],
    maps: _PersonMaps,
) -> None:
    if not ext.email:
        run.skipped_count += 1
        lines.append(f"user {ext.external_id} skipped (no email)")
        return
    person = maps.by_external_id.get(ext.external_id)
    changed = False
    if provider == "jumpcloud":
        try:
            email = maps.email_validator.validate_python(ext.email)
        except ValueError:
            run.skipped_count += 1
            lines.append("warning: user skipped (invalid email)")
            return
        owner = maps.by_email.get(email)
        if email in maps.reserved_emails or (person and owner and owner is not person):
            run.skipped_count += 1
            lines.append("warning: user skipped (conflicting email)")
            return
        if person is not None and person.email != email:
            old = person.email.strip().lower()
            if old != email:
                # Don't let a recycled address link a second ID later in this snapshot.
                maps.reserved_emails.add(old)
                maps.by_email.pop(old, None)
            person.email = email
            maps.by_email[email] = person
            changed = True
    else:
        email = ext.email.lower()
    if person is None:
        person = maps.by_email.get(email)
        if person is not None:  # adopt the manual record
            if person.source != "manual" or person.external_id:
                run.skipped_count += 1
                lines.append(
                    "warning: user skipped (email already linked)" if provider == "jumpcloud"
                    else f"user {ext.external_id} skipped (email already linked)"
                )
                return
            person.source = provider
            person.external_id = ext.external_id
            maps.by_external_id[ext.external_id] = person
            changed = True
            lines.append(f"person {person.email} linked by email")
    if ext.activity_known:
        maps.observed.add(ext.external_id)
    else:
        lines.append(f"warning: user {ext.external_id} has unknown activity; assignment skipped")
    if person is None:
        person = Person(
            full_name=ext.full_name,
            email=email,
            department=ext.department,
            is_active=ext.activity_known and ext.is_active,
            source=provider,
            external_id=ext.external_id,
        )
        db.add(person)
        db.flush()
        maps.by_external_id[ext.external_id] = person
        maps.by_email[email] = person
        run.created_count += 1
        lines.append(f"person {person.email} created")
        return
    changed |= _apply(person, "full_name", ext.full_name)
    changed |= _apply(person, "department", ext.department)
    if ext.activity_known:
        changed |= _apply(person, "is_active", ext.is_active)
    if changed:
        run.updated_count += 1
        lines.append(f"person {person.email} updated")
    else:
        run.skipped_count += 1


# --- Assets ---------------------------------------------------------------------


def _serial(value: str | None) -> str | None:
    """Keep the original case, but never use firmware defaults as identities."""
    if not isinstance(value, str):
        return None
    serial = value.strip()
    if not 3 <= len(serial) <= 100 or not serial.isascii() or any(
        not c.isalnum() and c not in "-_. " for c in serial
    ):
        return None
    key = "".join(c for c in serial.lower() if c.isalnum())
    if len(key) < 3 or not key.strip("0") or not key.strip("f") or key in {
        "unknown", "null", "none", "default", "defaultstring", "undefined", "notavailable",
        "notspecified", "notapplicable", "tobefilledbyoem", "oem", "systemserialnumber",
        "serialnumber", "noserial", "noserialnumber", "invalid", "123456789", "1234567890",
        "notset", "notprovided", "notpresent", "missing", "placeholder", "xxxxxxxx",
    }:
        return None
    return serial


def _hardware_uuid(raw: dict) -> str | None:
    value = raw.get("systemInsightsUUID")
    if not isinstance(value, str):
        return None
    return value.strip().lower() or None


class _AssetMaps:
    """Per-run lookup maps: one full-table read replaces per-device SELECTs.

    ``computer_detail`` is eager-loaded so ``_upsert_detail`` never lazy-loads
    per asset on later runs; only current assignments are needed for the
    ``open_assignment`` checks in ``_sync_assignment``.
    """

    def __init__(self, db: Session, provider: str, devices=()) -> None:
        self.by_external_id: dict[str, Asset] = {}
        self.blocked_ids: set[str] = set()
        self.historical: set[str] = set()
        self.approved_primary: set[str] = set()
        self.separate: set[str] = set()
        self.uuid_owners: dict[str, set[int]] = {}
        self.reserved_serials: set[str] = set()
        self.by_uuid: dict[str, Asset] = {}
        self.ambiguous_uuids: set[str] = set()
        self.snapshot_serials: set[str] = set()
        self.snapshot_uuids: set[str] = set()
        self.by_serial: dict[str, Asset] = {}
        query = select(Asset).options(
            selectinload(Asset.computer_detail), selectinload(Asset._current_assignment)
        )
        if provider == "jumpcloud":
            self.snapshot_serials = _duplicates(
                serial.lower() for device in devices if (serial := _serial(device.serial_number))
            )
            self.snapshot_uuids = _duplicates(_hardware_uuid(device.raw) for device in devices)
            # Lock before merging flags so a concurrent return/detach cannot be overwritten.
            query = (query.where(Asset.source.in_((provider, "manual")))
                     .order_by(Asset.id).with_for_update().execution_options(populate_existing=True))
        for asset in db.scalars(query):
            if asset.source == provider and asset.external_id:
                self.by_external_id[asset.external_id] = asset
            if provider == "jumpcloud":
                if serial := _serial(asset.serial_number):
                    key = serial.lower()
                    if key in self.by_serial:
                        self.reserved_serials.add(key)
                    self.by_serial[key] = asset
                if asset.computer_detail and (uuid := _hardware_uuid(asset.computer_detail.raw)):
                    self.uuid_owners.setdefault(uuid, set()).add(asset.id)
                    if uuid in self.by_uuid:
                        self.ambiguous_uuids.add(uuid)
                    self.by_uuid[uuid] = asset
            elif asset.serial_number:
                self.by_serial[asset.serial_number] = asset
        # Pin every Category for the run: the identity map only holds weak
        # references, so without a strong ref the per-device
        # ``db.get(Category, ...)`` in ``_maybe_correct_category`` re-SELECTs
        # the same row for every device.
        self.categories = {c.name: c for c in db.scalars(select(Category))}
        if provider == "jumpcloud":
            # Other providers reserve serials but cannot be adopted or updated.
            self.reserved_serials.update(s.strip().lower() for s in db.scalars(
                select(Asset.serial_number).where(
                    Asset.source.notin_((provider, "manual")), Asset.serial_number.is_not(None)
                )
            ))


def _check_device_coverage(maps: _AssetMaps, seen: set[str]) -> None:
    known = {
        key for key, asset in maps.by_external_id.items()
        if asset.deleted_at is None and not (asset.custom_fields or {}).get(MISSING_UPSTREAM_FLAG)
    }
    # A valid count can still describe a different organization or a narrowed key.
    if known and len(known - seen) * 2 >= len(known):
        problem(409, "At least half of known JumpCloud devices are absent. Check scope before retrying.")


def _upsert_asset(
    db: Session, provider: str, device: ExternalDevice, run: SyncRun, lines: list[str],
    maps: _AssetMaps, unavailable: set[str], *, observations=None,
) -> None:
    asset = maps.by_external_id.get(device.external_id)
    if asset is not None and asset.deleted_at is not None:
        run.skipped_count += 1
        lines.append(f"device {device.external_id} skipped (asset deleted)")
        return
    created = False
    changed = False
    jc = provider == "jumpcloud"
    serial = _serial(device.serial_number) if jc else device.serial_number
    key = serial.lower() if jc and serial else serial
    owner = maps.by_serial.get(key) if key else None
    candidate = asset or owner
    if jc:
        uuid = _hardware_uuid(device.raw)
        detail = candidate.computer_detail if candidate else None
        old_uuid = _hardware_uuid(detail.raw) if detail else None
        reported = _serial(device.raw.get("systemInsightsSerial"))
        old_serial = (asset.serial_number or "").strip().lower() if asset else None
        reasons = []
        if key and reported and key != reported.lower():
            reasons.append("Systems and System Insights serials disagree")
        primary = device.external_id in maps.approved_primary
        separate = device.external_id in maps.separate
        if key in maps.snapshot_serials and not primary:
            reasons.append("duplicate serial in JumpCloud")
        if key in maps.reserved_serials:
            reasons.append("serial reserved by multiple local records or another provider")
        if asset and owner and asset is not owner:
            reasons.append(f"serial belongs to asset {owner.asset_tag}")
        if key and old_serial and key != old_serial:
            reasons.append("serial differs from saved asset")
        if uuid in maps.snapshot_uuids and not (primary or separate):
            reasons.append("duplicate hardware UUID in JumpCloud")
        if uuid in maps.ambiguous_uuids and not separate:
            reasons.append("duplicate hardware UUID in local inventory")
        if uuid and old_uuid and uuid != old_uuid:
            reasons.append("hardware UUID differs from saved asset")
        if uuid in maps.by_uuid and maps.by_uuid[uuid] is not candidate and not separate:
            reasons.append(f"hardware UUID belongs to asset {maps.by_uuid[uuid].asset_tag}")
        if reasons:
            maps.blocked_ids.add(device.external_id)
            run.skipped_count += 1
            local = f"asset #{candidate.id} {candidate.asset_tag}, " if candidate else ""
            lines.append(f"warning: {local}system {device.external_id} skipped: {'; '.join(reasons)}")
            return
    adopted = asset is None and owner is not None
    if adopted:
        if owner.deleted_at is not None or owner.source != "manual" or owner.external_id:
            maps.blocked_ids.add(device.external_id)
            run.skipped_count += 1
            lines.append(
                f"warning: asset #{owner.id} {owner.asset_tag}, system {device.external_id} skipped: "
                f"serial belongs to {'deleted' if owner.deleted_at else 'linked'} asset" if jc
                else f"device {device.external_id} skipped (serial already linked or deleted)"
            )
            return
        asset = owner
        asset.source = provider
        asset.external_id = device.external_id
        maps.by_external_id[device.external_id] = asset
        changed = True
        lines.append(f"asset {asset.asset_tag} linked by serial")
    elif jc and asset and serial and not (asset.serial_number or "").strip():
        asset.serial_number = serial
        maps.by_serial[key] = asset
        changed = True
    hint = device.category_hint or ("Unclassified" if jc else "Laptop")
    if asset is None:
        category = _get_or_create_category(db, hint, lines, maps)
        asset = Asset(
            asset_tag=next_asset_tag(db),
            serial_number=serial,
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
        maps.by_external_id[device.external_id] = asset
        if key:
            maps.by_serial[key] = asset
        created = True
        lines.append(f"asset {asset.asset_tag} created")
    fields = dict(asset.custom_fields or {})
    if jc and uuid:
        maps.by_uuid[uuid] = asset
    if jc and adopted:
        fields.pop(SYNCED_HINT_FIELD, None)
    elif created or _maybe_correct_category(db, asset, hint, lines, maps):
        fields[SYNCED_HINT_FIELD] = hint
        changed = True
    elif not jc:
        fields[SYNCED_HINT_FIELD] = hint
    # Only refresh JumpCloud values that are still exactly as we last wrote them.
    # Adopted records and older rows without provenance retain nonempty local values.
    previous = fields.get("jumpcloud_synced_fields")
    managed = previous.copy() if jc and not adopted and isinstance(previous, dict) else {}
    hardware_incomplete = SYSTEM_INFO_PATH in unavailable or any(
        path.startswith(APPLE_MDMS_PATH) for path in unavailable
    )
    for attr in ("name", "brand", "model"):
        current = getattr(asset, attr)
        value = getattr(device, attr)
        if jc and created:
            if current:
                managed[attr] = current
            continue
        if jc and current and managed.get(attr) != current:
            managed.pop(attr, None)
            continue
        if not value or (attr != "name" and hardware_incomplete and current):
            continue
        if jc and attr == "name" and value in (device.external_id, device.serial_number):
            continue
        if attr == "model" and _is_model_refinement(current, value):
            continue
        changed |= _apply(asset, attr, value)
        if jc:
            managed[attr] = value
    if jc:
        if managed:
            fields["jumpcloud_synced_fields"] = managed
        else:
            fields.pop("jumpcloud_synced_fields", None)
    if fields != asset.custom_fields:
        asset.custom_fields = fields
        changed = True
    if MISSING_UPSTREAM_FLAG in (asset.custom_fields or {}):
        fields = dict(asset.custom_fields)
        fields.pop(MISSING_UPSTREAM_FLAG)
        asset.custom_fields = fields
        changed = True
        lines.append(f"asset {asset.asset_tag} present upstream again")
    changed |= _upsert_detail(db, asset, device, unavailable)
    if observations is not None:
        changed |= fleet.merge(asset.computer_detail, device.external_id, **observations)
    if created:
        run.created_count += 1
    elif changed:
        run.updated_count += 1
        lines.append(f"asset {asset.asset_tag} updated")
    else:
        run.skipped_count += 1


def _sync_assignment(
    db: Session,
    provider: str,
    device: ExternalDevice,
    lines: list[str],
    people: _PersonMaps,
    assets: _AssetMaps,
) -> bool | None:
    """Turn an upstream device->user binding into an assignment — create-only.

    An asset flagged with ``ASSIGNMENT_SYNC_IGNORED_FLAG`` opts out of this
    phase entirely: without it, every run re-creates the assignment as soon as
    the asset has no open assignment, so an admin's deliberate return or
    reassignment would be undone on the next run.

    Otherwise an assignment is created ONLY when the asset has no open
    assignment and the bound person exists and is active (same mechanics as the
    API assign flow via
    ``services.assets.apply_assignment``: status flips to ``assigned``, audit
    entry with actor "sync"). Everything else is a logged skip: the sync never
    auto-returns, never reassigns over an open assignment — even to a different
    person — and a disappeared upstream binding never closes an open assignment
    (people offboard messily; humans decide returns). No ``asset.assigned``
    webhook is emitted here — the run itself emits ``sync.completed`` after
    commit.
    """
    asset = assets.by_external_id.get(device.external_id)
    if asset is None or asset.deleted_at is not None:
        return
    if (asset.custom_fields or {}).get(SHARED_DEVICE):
        return
    if (asset.custom_fields or {}).get(ASSIGNMENT_SYNC_IGNORED_FLAG):
        lines.append(
            f"asset {asset.asset_tag} upstream binding ignored "
            "(assignment sync disabled for this asset)"
        )
        return
    if provider == "jumpcloud":
        if (device.external_id in assets.blocked_ids or device.external_id in assets.approved_primary
                or device.external_id in assets.separate or device.external_id in assets.historical):
            return
        primary = (device.raw.get("primarySystemUser") or {}).get("id")
        if primary != device.assigned_user_external_id:
            lines.append(f"asset {asset.asset_tag} direct access only — review custody")
            return
        if device.assigned_user_external_id not in people.observed:
            lines.append(f"asset {asset.asset_tag} primary user absent this run — assignment skipped")
            return
    person = people.by_external_id.get(device.assigned_user_external_id)
    open_assignment = asset.open_assignment
    if open_assignment is not None:
        if person is not None and open_assignment.person_id == person.id:
            return  # already assigned to the bound person — idempotent, silent
        bound = person.email if person is not None else device.assigned_user_external_id
        lines.append(
            f"asset {asset.asset_tag} bound to {bound} upstream "
            "but already assigned locally — skipped"
        )
        return
    if person is None:
        lines.append(
            f"asset {asset.asset_tag} bound to unknown user "
            f"{device.assigned_user_external_id} upstream — assignment skipped"
        )
        return
    if not person.is_active:
        lines.append(
            f"asset {asset.asset_tag} bound to {person.email} upstream "
            "but person is inactive — assignment skipped"
        )
        return
    if asset.status in UNASSIGNABLE_STATUSES or (
        provider == "jumpcloud" and asset.status != "in_stock"
    ):
        lines.append(
            f"asset {asset.asset_tag} is {asset.status} — "
            f"assignment to {person.email} skipped"
        )
        return
    label = provider_label(provider)
    apply_assignment(
        db, asset, person, f"Synced from {label} device binding", _SYSTEM_ACTOR,
        require_stock=provider == "jumpcloud",
    )
    lines.append(f"asset {asset.asset_tag} assigned to {person.email}")
    return True


def _upsert_detail(
    db: Session, asset: Asset, device: ExternalDevice, unavailable: set[str],
) -> bool:
    detail = asset.computer_detail
    changed = False
    if detail is None:
        detail = ComputerDetail(asset=asset)
        db.add(detail)
        changed = True
    raw = device.raw
    if asset.source == "jumpcloud":
        # Keep only identity and warranty inputs, including dates from older snapshots.
        previous = detail.raw or {}
        keys = ("_id", "systemInsightsUUID", "systemInsightsCollectedAt",
                *_SYNCED_PURCHASE_KEYS, *_SYNCED_WARRANTY_KEYS)
        raw = {}
        for key in keys:
            value = device.raw.get(key) or previous.get(key)
            if isinstance(value, str) and value:
                raw[key] = value
    preserve = set()
    if SYSTEM_INFO_PATH in unavailable:
        preserve.update(("cpu", "memory_gb"))
    if DISK_INFO_PATH in unavailable or MOUNTS_PATH in unavailable:
        preserve.add("storage_gb")
    if INTERFACE_DETAILS_PATH in unavailable:
        preserve.add("mac_addresses")
    if any(path.startswith(APPLE_MDMS_PATH) for path in unavailable):
        preserve.update(("mac_addresses", "storage_gb"))
    for attr, value in (
        ("hostname", device.hostname),
        ("os", device.os),
        ("os_version", device.os_version),
        ("cpu", device.cpu),
        ("memory_gb", device.memory_gb),
        ("storage_gb", device.storage_gb),
        ("mac_addresses", device.mac_addresses),
        ("agent_version", device.agent_version),
        ("raw", raw),
    ):
        if asset.source == "jumpcloud" and (
            value in (None, "", [], {}) or (attr in preserve and getattr(detail, attr))
        ):
            continue
        changed |= _apply(detail, attr, value)
    if (device.last_contact_at is not None or asset.source != "jumpcloud") and not _same_datetime(
        detail.last_contact_at, device.last_contact_at
    ):
        detail.last_contact_at = device.last_contact_at
        changed = True
    return changed


def _maybe_correct_category(
    db: Session, asset: Asset, hint: str, lines: list[str], maps: _AssetMaps | None = None,
) -> bool:
    """Recategorize an already-synced asset when its hint changes — conservatively.

    Only two cases may move an asset (both mean the user never chose the
    current category themselves):

    1. A stored ``synced_category_hint`` exists and the current category still
       equals it — the category is whatever a previous sync set.
    2. Outside JumpCloud, no stored hint exists (legacy rows), the asset
       sits in "Laptop"/"Desktop" and the new hint is "Mobile Phone"/"Tablet" —
       the targeted migration for phones/tablets mis-created as computers.

    Anything else (manual/adopted assets, user overrides) is never touched.
    """
    if asset.source == "jumpcloud" and (
        hint == "Unclassified" or not (asset.custom_fields or {}).get(SYNCED_HINT_FIELD)
    ):
        # No ownership evidence: adopted, explicitly overridden, or a legacy record.
        return False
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
    asset.category_id = _get_or_create_category(db, hint, lines, maps).id
    lines.append(f"asset {asset.asset_tag} category corrected to {hint}")
    return True


def _get_or_create_category(
    db: Session, name: str, lines: list[str], maps: _AssetMaps | None,
) -> Category:
    category = (maps.categories.get(name) if maps else
                db.scalar(select(Category).where(Category.name == name)))
    if category is None:
        category = Category(name=name, is_computer=name in COMPUTER_HINTS)
        db.add(category)
        db.flush()
        if maps:
            maps.categories[name] = category
        lines.append(f"category {name!r} created")
        # The web layer caches lookup lists (app.services.lookups); the sync
        # engine creates categories directly, so invalidate on its behalf.
        invalidate_cache()
    return category


def _reconcile_missing(
    db: Session, provider: str, seen: set[str], run: SyncRun, lines: list[str]
) -> None:
    """Flag assets from this source that this run's upstream no longer reports."""
    for asset in db.scalars(
        select(Asset).where(Asset.source == provider, Asset.deleted_at.is_(None))
    ):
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


def _is_model_refinement(current: str | None, upstream: str) -> bool:
    """True when the stored model is a refinement of the coarser upstream one.

    Providers often report only a family name ("MacBook Air", "Mac mini");
    admins refine that to the exact model ("MacBook Air (M1, 2020)
    (MacBookAir10,1)"). A refresh must never roll that refinement back, so the
    upstream value is skipped when the stored model starts with it. A genuinely
    different upstream model (device replaced under the same record) still
    applies.
    """
    if not current:
        return False
    return current.strip().lower().startswith(upstream.strip().lower())


def _apply(obj: object, attr: str, value: object) -> bool:
    """Set ``attr`` to ``value``; return True when it actually changed."""
    if getattr(obj, attr) == value:
        return False
    setattr(obj, attr, value)
    return True


def _same_datetime(old: datetime | None, new: datetime | None) -> bool:
    if old is None or new is None:
        return old == new
    return as_utc(old) == as_utc(new)
