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
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.db import get_session_factory
from app.errors import problem
from app.integrations import CONNECTORS, ExternalDevice, ExternalUser, decrypt_settings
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
from app.services.assets import UNASSIGNABLE_STATUSES, apply_assignment, next_asset_tag
from app.services.audit import write_audit
from app.services.auth import Actor
from app.services.lookups import invalidate_cache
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
    try:
        connector = CONNECTORS.get(integration.provider)
        if connector is None:
            raise RuntimeError(f"No connector registered for provider {integration.provider!r}.")
        settings = decrypt_settings(integration.settings_encrypted)
        provider = integration.provider
        # Materialize every connector result before the first DB write of the
        # run: SQLite holds the write lock from first flush to commit, and the
        # connectors paginate HTTP lazily — interleaving would block every web
        # mutation for the duration of a slow tenant's sync. Memory cost is
        # ~1-2 KB per row, fine at this scale.
        users = list(connector.fetch_users(settings))
        devices = list(connector.fetch_devices(settings))
        # Preload lookup maps once per run and resolve every upsert from them
        # (maintained as rows are created) instead of 2-4 SELECTs per row; the
        # old email fallback in particular was an unindexable lower(email)
        # full-table scan per synced user.
        people = _PersonMaps(db, provider)
        assets = _AssetMaps(db, provider)
        for user in users:
            _upsert_person(db, provider, user, run, lines, people)
        seen: set[str] = set()
        for device in devices:
            seen.add(device.external_id)
            _upsert_asset(db, provider, device, run, lines, assets)
        # Bindings run after every upsert so both maps are complete: a device
        # can be bound to a user that appears later in the same run.
        for device in devices:
            if device.assigned_user_external_id:
                _sync_assignment(db, provider, device, lines, people, assets)
        # Optional connector extension (see app.integrations.base.Connector):
        # surface non-fatal fetch warnings in the run log.
        for warning in getattr(connector, "pop_warnings", list)():
            lines.append(f"warning: {warning}")
        _reconcile_missing(db, integration.provider, seen, run, lines)
        run.status = "success"
    except Exception as exc:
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


class _PersonMaps:
    """Per-run lookup maps: one full-table read replaces per-user SELECTs."""

    def __init__(self, db: Session, provider: str) -> None:
        self.by_external_id: dict[str, Person] = {}
        self.by_email: dict[str, Person] = {}
        for person in db.scalars(select(Person)):
            if person.source == provider and person.external_id:
                self.by_external_id[person.external_id] = person
            self.by_email[person.email.lower()] = person


def _upsert_person(
    db: Session, provider: str, ext: ExternalUser, run: SyncRun, lines: list[str],
    maps: _PersonMaps,
) -> None:
    if not ext.email:
        run.skipped_count += 1
        lines.append(f"user {ext.external_id} skipped (no email)")
        return
    email = ext.email.lower()  # emails are stored lowercased (see app.services.people)
    person = maps.by_external_id.get(ext.external_id)
    changed = False
    if person is None:
        person = maps.by_email.get(email)
        if person is not None:  # adopt the manual record
            if person.source != "manual" or person.external_id:
                run.skipped_count += 1
                lines.append(f"user {ext.external_id} skipped (email already linked)")
                return
            person.source = provider
            person.external_id = ext.external_id
            maps.by_external_id[ext.external_id] = person
            changed = True
            lines.append(f"person {person.email} linked by email")
    if person is None:
        person = Person(
            full_name=ext.full_name,
            email=email,
            department=ext.department,
            is_active=ext.is_active,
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
    changed |= _apply(person, "is_active", ext.is_active)
    if changed:
        run.updated_count += 1
        lines.append(f"person {person.email} updated")
    else:
        run.skipped_count += 1


# --- Assets ---------------------------------------------------------------------


class _AssetMaps:
    """Per-run lookup maps: one full-table read replaces per-device SELECTs.

    ``computer_detail`` is eager-loaded so ``_upsert_detail`` never lazy-loads
    per asset on later runs; ``assignments`` likewise for the
    ``open_assignment`` checks in ``_sync_assignment``.
    """

    def __init__(self, db: Session, provider: str) -> None:
        self.by_external_id: dict[str, Asset] = {}
        self.by_serial: dict[str, Asset] = {}
        for asset in db.scalars(
            select(Asset).options(
                selectinload(Asset.computer_detail), selectinload(Asset.assignments)
            )
        ):
            if asset.source == provider and asset.external_id:
                self.by_external_id[asset.external_id] = asset
            if asset.serial_number:
                self.by_serial[asset.serial_number] = asset
        # Pin every Category for the run: the identity map only holds weak
        # references, so without a strong ref the per-device
        # ``db.get(Category, ...)`` in ``_maybe_correct_category`` re-SELECTs
        # the same row for every device.
        self._pinned_categories = db.scalars(select(Category)).all()


def _upsert_asset(
    db: Session, provider: str, device: ExternalDevice, run: SyncRun, lines: list[str],
    maps: _AssetMaps,
) -> None:
    asset = maps.by_external_id.get(device.external_id)
    if asset is not None and asset.deleted_at is not None:
        run.skipped_count += 1
        lines.append(f"device {device.external_id} skipped (asset deleted)")
        return
    created = False
    changed = False
    if asset is None and device.serial_number:
        asset = maps.by_serial.get(device.serial_number)
        if asset is not None:  # adopt the manual record instead of duplicating it
            if asset.deleted_at is not None or asset.source != "manual" or asset.external_id:
                run.skipped_count += 1
                lines.append(
                    f"device {device.external_id} skipped (serial already linked or deleted)"
                )
                return
            asset.source = provider
            asset.external_id = device.external_id
            maps.by_external_id[device.external_id] = asset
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
        maps.by_external_id[device.external_id] = asset
        if device.serial_number:
            maps.by_serial[device.serial_number] = asset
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
    if device.model and not _is_model_refinement(asset.model, device.model):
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


def _sync_assignment(
    db: Session,
    provider: str,
    device: ExternalDevice,
    lines: list[str],
    people: _PersonMaps,
    assets: _AssetMaps,
) -> None:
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
    if (asset.custom_fields or {}).get(ASSIGNMENT_SYNC_IGNORED_FLAG):
        lines.append(
            f"asset {asset.asset_tag} upstream binding ignored "
            "(assignment sync disabled for this asset)"
        )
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
    if asset.status in UNASSIGNABLE_STATUSES:
        lines.append(
            f"asset {asset.asset_tag} is {asset.status} — "
            f"assignment to {person.email} skipped"
        )
        return
    label = provider_label(provider)
    apply_assignment(
        db, asset, person, f"Synced from {label} device binding", _SYSTEM_ACTOR
    )
    lines.append(f"asset {asset.asset_tag} assigned to {person.email}")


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
