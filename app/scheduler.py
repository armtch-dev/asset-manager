"""APScheduler wiring for periodic integration syncs and webhook reminders.

``start_scheduler()``/``stop_scheduler()`` are exported for the app lifespan
(wired by the orchestrator); the scheduler never starts when ENVIRONMENT=test.
Every minute it checks for enabled integrations that are due (never synced, or
``last_sync_at`` older than ``sync_interval_minutes``) and runs them. Once a
day it emits ``license.renewal_due`` webhook events for licenses renewing
within 60/30/7 days (see ``app.services.webhooks.check_license_renewals``).
"""

from __future__ import annotations

import logging
from datetime import UTC, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import Integration, utcnow
from app.services.sync import create_run, execute_run
from app.services.webhooks import check_license_renewals

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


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
    _scheduler.start()
    logger.info("Integration sync scheduler started")
    return _scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Integration sync scheduler stopped")
