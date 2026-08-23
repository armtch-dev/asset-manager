"""APScheduler wiring for periodic integration syncs and webhook reminders.

``start_scheduler()``/``stop_scheduler()`` are exported for the app lifespan
(wired by the orchestrator); the scheduler never starts when ENVIRONMENT=test.
Every minute it checks for enabled integrations that are due (never synced, or
``last_sync_at`` older than ``sync_interval_minutes``) and runs them. Once a
day it emits ``license.renewal_due`` webhook events for licenses renewing
within 60/30/7 days (see ``app.services.webhooks.check_license_renewals``) and
refreshes the cached GitHub release version used by the sidebar footer (see
``app.services.updates``). On startup, once it wins the scheduler lock, it also
sweeps sync runs a previous process left ``running`` when it died mid-sync (see
``app.services.sync.finalize_stale_runs``).
"""

from __future__ import annotations

import fcntl
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from typing import IO

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import Integration, SyncRun, as_utc, utcnow
from app.services.sync import create_run, execute_run, finalize_stale_runs
from app.services.updates import refresh_update_status
from app.services.webhooks import check_license_renewals

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_lock_file: IO | None = None

#: Due runs execute here instead of sequentially in the scheduler thread, so one
#: slow connector no longer delays every other integration in the same tick.
#: Small on purpose: syncs hold the SQLite write lock during their upsert phase,
#: so more than two concurrent writers would mostly contend with each other.
#: Lazy (and patchable in tests): threads only spawn on the first submit.
_sync_executor: ThreadPoolExecutor | None = None


def _get_sync_executor() -> ThreadPoolExecutor:
    global _sync_executor
    if _sync_executor is None:
        _sync_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sync")
    return _sync_executor


def _acquire_scheduler_lock() -> bool:
    """Elect the single scheduler process via a non-blocking OS file lock.

    Every uvicorn worker runs the app lifespan, so with WEB_WORKERS>1 each
    worker would otherwise start its own APScheduler and the 1-minute tick
    would race ``check_due_integrations`` in every worker (duplicate concurrent
    sync runs into one DB). The first worker to flock data_dir/.scheduler.lock
    wins and holds the lock for its process lifetime; the OS releases it if the
    process dies. Limitation: flock only coordinates processes sharing the
    data_dir volume on one host (our single-host Docker deployment) — a
    multi-host deployment still needs an external scheduler.
    """
    global _lock_file
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (settings.data_dir / ".scheduler.lock").open("a")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return False
    _lock_file = lock_file
    return True


def _release_scheduler_lock() -> None:
    global _lock_file
    if _lock_file is not None:
        fcntl.flock(_lock_file.fileno(), fcntl.LOCK_UN)
        _lock_file.close()
        _lock_file = None


def check_due_integrations() -> None:
    """Create and execute a sync run for every enabled integration that is due."""
    now = utcnow()
    run_ids: list[int] = []
    with get_session_factory()() as db:
        for integration in db.scalars(select(Integration).where(Integration.enabled.is_(True))):
            last = as_utc(integration.last_sync_at)  # SQLite round-trips as naive UTC
            if last is not None and last + timedelta(
                minutes=integration.sync_interval_minutes
            ) > now:
                continue
            # An API-triggered run may still be in flight (BackgroundTasks in
            # this or another worker): never start a second run for the same
            # integration. The partial unique index in create_run closes the
            # remaining race.
            if db.scalar(
                select(SyncRun.id)
                .where(
                    SyncRun.integration_id == integration.id,
                    SyncRun.status == "running",
                )
                .limit(1)
            ) is not None:
                logger.info(
                    "Integration %s has a running sync; skipping this tick", integration.id
                )
                continue
            try:
                run = create_run(db, integration)
            except HTTPException:
                # Lost a race with another worker's API-triggered run.
                logger.info(
                    "Integration %s already has a sync in progress; skipping", integration.id
                )
                continue
            run_ids.append(run.id)
            logger.info(
                "Scheduling sync for integration %s (%s)", integration.id, integration.name
            )
    for run_id in run_ids:
        _get_sync_executor().submit(execute_run, run_id)  # execute_run never raises


def _sweep_stale_runs() -> None:
    """Finalize sync runs a previous process left ``running`` when it died.

    Only safe from the lock-owning process at startup, and only there: at that
    moment this process has started no sync of its own, and holding the flock
    proves no other worker's scheduler is mid-run. (With WEB_WORKERS>1 a
    non-owning worker can still execute an API-triggered sync via
    BackgroundTasks — but only once it has served a request, which cannot have
    happened before the lifespan startup that calls this.)

    Never raises: a failed sweep must not take the app down with it.
    """
    try:
        with get_session_factory()() as db:
            swept = finalize_stale_runs(db)
    except Exception:  # cosmetic repair must never take startup down with it
        logger.exception("Failed to finalize interrupted sync runs")
        return
    if swept:
        logger.info("Finalized %s sync run(s) interrupted by a previous process", swept)


def start_scheduler() -> BackgroundScheduler | None:
    """Start the background scheduler (no-op in tests and when already running)."""
    global _scheduler
    if get_settings().environment == "test":
        return None
    if _scheduler is not None:
        return _scheduler
    if not _acquire_scheduler_lock():
        logger.info("Another worker holds the scheduler lock; not starting a scheduler here")
        return None
    _sweep_stale_runs()
    _scheduler = BackgroundScheduler(timezone=UTC)
    _scheduler.add_job(
        check_due_integrations,
        "interval",
        minutes=1,
        id="integration-sync",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        check_license_renewals,  # never raises
        "cron",
        hour=7,
        minute=0,
        id="license-renewal-webhooks",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.add_job(
        refresh_update_status,  # never raises
        "cron",
        hour=8,
        minute=0,
        id="update-check-refresh",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    logger.info("Integration sync scheduler started")
    return _scheduler


def stop_scheduler() -> None:
    global _scheduler, _sync_executor
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Integration sync scheduler stopped")
    if _sync_executor is not None:
        _sync_executor.shutdown(wait=False, cancel_futures=True)
        _sync_executor = None
    _release_scheduler_lock()
