"""APScheduler wiring for periodic integration syncs and webhook reminders.

``start_scheduler()``/``stop_scheduler()`` are exported for the app lifespan
(wired by the orchestrator); the scheduler never starts when ENVIRONMENT=test.
Every minute it checks for enabled integrations that are due (never synced, or
``last_sync_at`` older than ``sync_interval_minutes``) and runs them. Once a
day it emits ``license.renewal_due`` webhook events for licenses renewing
within 60/30/7 days (see ``app.services.webhooks.check_license_renewals``) and
refreshes the cached GitHub release version used by the sidebar footer (see
``app.services.updates``).
"""

from __future__ import annotations

import fcntl
import logging
from datetime import UTC, timedelta
from typing import IO

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import Integration, utcnow
from app.services.sync import create_run, execute_run
from app.services.updates import refresh_update_status
from app.services.webhooks import check_license_renewals

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_lock_file: IO | None = None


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
            last = integration.last_sync_at
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=UTC)  # SQLite round-trips as naive UTC
            if last is not None and last + timedelta(
                minutes=integration.sync_interval_minutes
            ) > now:
                continue
            run = create_run(db, integration)
            run_ids.append(run.id)
            logger.info(
                "Scheduling sync for integration %s (%s)", integration.id, integration.name
            )
    for run_id in run_ids:
        execute_run(run_id)  # never raises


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
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Integration sync scheduler stopped")
    _release_scheduler_lock()
