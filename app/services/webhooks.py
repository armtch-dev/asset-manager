"""Outbound webhook notifications (n8n-friendly).

CRUD plus a fire-and-forget ``emit(event, data)`` used by the other services
*after* their transaction commits. Emission never raises to callers: subscriber
lookup happens in a fresh session (``get_session_factory``), and deliveries run
on a small daemon thread pool with retries. Each delivery is recorded as a
``WebhookDelivery`` row (pruned to the newest ``MAX_DELIVERIES`` per webhook)
and mirrored onto ``webhook.last_delivery_*``.

Testing escape hatches
    - ``emit(..., wait=True)`` runs deliveries synchronously in the caller's
      thread (used by tests; the renewal job uses the default async path so a
      dead subscriber can't stall the scheduler thread).
    - The executor is the module-global ``_executor``; tests may monkeypatch it
      with an inline stub (anything exposing ``submit(fn, *args)``).
    - ``BACKOFF_SECONDS`` is a module constant; patch it to ``(0, 0)`` to make
      retry tests instant.

license.renewal_due dedupe
    A durable reminder row records each license, renewal date and threshold
    before queueing deliveries, independently of delivery history pruning.
    No subscribers means no row, so subscribing later still sends reminders.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from urllib.parse import urlparse

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.errors import problem
from app.integrations.base import decrypt_settings, encrypt_settings
from app.models import License, LicenseRenewalReminder, Webhook, WebhookDelivery, utcnow
from app.schemas.webhooks import WebhookCreate, WebhookRead, WebhookUpdate
from app.services.audit import build_diff, mask_value, write_audit
from app.services.auth import Actor
from app.services.lookups import check_unique_name
from app.version import app_version

logger = logging.getLogger(__name__)

#: Event catalog; ``emit`` refuses (logs and drops) anything not listed here.
EVENTS = (
    "asset.created",
    "asset.assigned",
    "asset.returned",
    "asset.report_stolen",
    "asset.warranty_updated",
    "person.created",
    "license.renewal_due",
    "sync.completed",
    "sync.failed",
    "register.decided",
    "import.completed",
)

MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (5.0, 25.0)  # sleep between attempts; patchable in tests
DELIVERY_TIMEOUT = 10.0
MAX_DELIVERIES = 200  # per webhook; older rows are pruned on write
RENEWAL_THRESHOLDS = (60, 30, 7)  # days before renewal_date

# Hostname suffixes that count as "on-prem" for the plain-http exception below.
_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa")

_executor: ThreadPoolExecutor | None = None


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="webhook")
    return _executor


# --- URL validation ---------------------------------------------------------------


def _is_private_host(host: str) -> bool:
    """Lexical private/localhost check (no DNS resolution, so it cannot block).

    True for ``localhost``, RFC 1918 / loopback / link-local IP literals, and
    common on-prem suffixes (.local/.internal/.lan/.home.arpa).
    """
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def validate_url(url: str) -> None:
    """Require https://; plain http:// is allowed only for private/localhost
    hosts so self-hosted n8n instances without TLS keep working."""
    parsed = urlparse(url)
    if not parsed.hostname:
        problem(422, "Webhook URL must include a host.")
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http":
        if _is_private_host(parsed.hostname):
            return
        problem(
            422,
            "Webhook URL must use https:// (plain http is only allowed for "
            "private/localhost hosts, e.g. an on-prem n8n).",
        )
    problem(422, f"Unsupported webhook URL scheme {parsed.scheme!r}; use https://.")


def _validate_events(events: list[str]) -> None:
    unknown = [event for event in events if event not in EVENTS]
    if unknown:
        problem(
            422,
            f"Unknown event(s): {', '.join(sorted(unknown))}. "
            f"Supported: {', '.join(EVENTS)}.",
        )


# --- Secret helpers ---------------------------------------------------------------


def _encrypt_secret(secret: str | None) -> str | None:
    return encrypt_settings({"secret": secret}) if secret else None


def _plain_secret(webhook: Webhook) -> str | None:
    if not webhook.secret_encrypted:
        return None
    return decrypt_settings(webhook.secret_encrypted).get("secret")


def masked_secret(webhook: Webhook) -> str | None:
    secret = _plain_secret(webhook)
    return mask_value(secret) if secret else None


def to_read(webhook: Webhook) -> WebhookRead:
    """Build the API representation; the secret is always masked."""
    read = WebhookRead.model_validate(webhook)
    read.secret = masked_secret(webhook)
    return read


# --- CRUD -------------------------------------------------------------------------


def _check_unique_name(db: Session, name: str, exclude_id: int | None = None) -> None:
    check_unique_name(db, Webhook, name, "webhook", exclude_id=exclude_id)


def list_webhooks(db: Session) -> list[Webhook]:
    return list(db.scalars(select(Webhook).order_by(Webhook.name.asc())))


def get_webhook(db: Session, webhook_id: int) -> Webhook:
    webhook = db.get(Webhook, webhook_id)
    if webhook is None:
        problem(404, f"Webhook {webhook_id} not found.")
    return webhook


def create_webhook(db: Session, payload: WebhookCreate, actor: Actor) -> Webhook:
    name = payload.name.strip()
    if not name:
        problem(422, "Webhook name is required.")
    validate_url(payload.url)
    _validate_events(payload.events)
    _check_unique_name(db, name)
    webhook = Webhook(
        name=name,
        url=payload.url,
        secret_encrypted=_encrypt_secret(payload.secret),
        events=list(payload.events),
        enabled=payload.enabled,
    )
    db.add(webhook)
    db.flush()
    write_audit(
        db, actor, "create", "webhook", webhook.id,
        build_diff({}, {
            "name": name,
            "url": payload.url,
            "events": list(payload.events),
            "enabled": payload.enabled,
            "secret": mask_value(payload.secret) if payload.secret else None,
        }),
    )
    db.commit()
    return webhook


def update_webhook(db: Session, webhook_id: int, payload: WebhookUpdate, actor: Actor) -> Webhook:
    webhook = get_webhook(db, webhook_id)
    data = payload.model_dump(exclude_unset=True)
    before: dict = {}
    after: dict = {}
    if "secret" in data:
        secret = data.pop("secret")
        before["secret"] = masked_secret(webhook)
        webhook.secret_encrypted = _encrypt_secret(secret)
        after["secret"] = mask_value(secret) if secret else None
    if "url" in data:
        validate_url(data["url"])
    if "events" in data:
        data["events"] = list(data["events"] or [])
        _validate_events(data["events"])
    if "name" in data:
        data["name"] = data["name"].strip()
        if not data["name"]:
            problem(422, "Webhook name is required.")
        _check_unique_name(db, data["name"], exclude_id=webhook.id)
    for key, value in data.items():
        before[key] = getattr(webhook, key)
        after[key] = value
        setattr(webhook, key, value)
    diff = build_diff(before, after)
    if diff["after"]:
        write_audit(db, actor, "update", "webhook", webhook.id, diff)
    db.commit()
    return webhook


def delete_webhook(db: Session, webhook_id: int, actor: Actor) -> None:
    webhook = get_webhook(db, webhook_id)
    write_audit(
        db, actor, "delete", "webhook", webhook.id,
        build_diff({"name": webhook.name, "url": webhook.url}, {}),
    )
    db.delete(webhook)  # deliveries cascade via the relationship
    db.commit()


def list_deliveries(db: Session, webhook_id: int, *, limit: int = 20) -> list[WebhookDelivery]:
    get_webhook(db, webhook_id)  # 404 when the webhook is unknown
    stmt = (
        select(WebhookDelivery)
        .where(WebhookDelivery.webhook_id == webhook_id)
        .order_by(WebhookDelivery.id.desc())
        .limit(limit)
    )
    return list(db.scalars(stmt).all())


def deliveries_by_webhook(
    db: Session, webhook_ids: list[int], *, limit: int = 20
) -> dict[int, list[WebhookDelivery]]:
    """Delivery history for many webhooks in ONE query, grouped by webhook.

    The admin webhooks tab used to call ``list_deliveries`` once per webhook
    (2 queries each); this collapses that to a single scan, and rows arrive
    newest-first so each bucket simply keeps the first ``limit``.
    """
    if not webhook_ids:
        return {}
    rows = db.scalars(
        select(WebhookDelivery)
        .where(WebhookDelivery.webhook_id.in_(webhook_ids))
        .order_by(WebhookDelivery.id.desc())
    ).all()
    grouped: dict[int, list[WebhookDelivery]] = {webhook_id: [] for webhook_id in webhook_ids}
    for row in rows:
        bucket = grouped.get(row.webhook_id)
        if bucket is not None and len(bucket) < limit:
            bucket.append(row)
    return grouped


# --- Delivery ---------------------------------------------------------------------


def _build_payload(event: str, data: dict) -> dict:
    return {
        "event": event,
        "timestamp": utcnow().isoformat(),
        "data": data,
        "app": "asset-manager",
        "version": app_version(),
    }


def _headers(event: str, secret: str | None, body: bytes) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "X-AssetManager-Event": event}
    if secret:
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers["X-AssetManager-Signature"] = f"sha256={signature}"
    return headers


def _record_delivery(
    webhook_id: int, event: str, payload: dict, attempts: int, status: str,
    response_code: int | None,
) -> None:
    with get_session_factory()() as db:
        webhook = db.get(Webhook, webhook_id)
        if webhook is None:  # deleted while the delivery was in flight
            return
        db.add(
            WebhookDelivery(
                webhook_id=webhook_id,
                event=event,
                payload=payload,
                attempts=attempts,
                status=status,
                response_code=response_code,
            )
        )
        webhook.last_delivery_at = utcnow()
        webhook.last_delivery_status = status
        db.flush()
        stale_ids = db.scalars(
            select(WebhookDelivery.id)
            .where(WebhookDelivery.webhook_id == webhook_id)
            .order_by(WebhookDelivery.id.desc())
            .offset(MAX_DELIVERIES)  # keep the newest MAX_DELIVERIES rows
        ).all()
        if stale_ids:
            db.execute(delete(WebhookDelivery).where(WebhookDelivery.id.in_(stale_ids)))
        db.commit()


def _deliver(webhook_id: int, url: str, secret: str | None, event: str,
             payload: dict, body: bytes) -> None:
    """POST one event to one webhook with retries; records the outcome. Never raises."""
    attempts = 0
    status = "failed"
    response_code: int | None = None
    headers = _headers(event, secret, body)
    try:
        for attempt in range(MAX_ATTEMPTS):
            attempts += 1
            try:
                response = httpx.post(url, content=body, headers=headers,
                                      timeout=DELIVERY_TIMEOUT)
                response_code = response.status_code
                if 200 <= response.status_code < 300:
                    status = "success"
                    break
                logger.warning("Webhook %s: %s returned HTTP %s (attempt %s/%s)",
                               webhook_id, event, response.status_code, attempts, MAX_ATTEMPTS)
            except httpx.HTTPError as exc:
                logger.warning("Webhook %s: %s delivery error (attempt %s/%s): %s",
                               webhook_id, event, attempts, MAX_ATTEMPTS, exc)
            if attempt < MAX_ATTEMPTS - 1:
                time.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
        _record_delivery(webhook_id, event, payload, attempts, status, response_code)
    except Exception:
        logger.exception("Webhook %s: recording %s delivery failed", webhook_id, event)


def emit(event: str, data: dict, *, wait: bool = False) -> bool:
    """Fan an event out to every enabled webhook subscribed to it.

    Call AFTER the originating transaction commits. Subscribers are selected in
    a fresh session (never the caller's); deliveries run on the module thread
    pool unless ``wait=True`` (synchronous, for tests and the scheduler).
    Returns whether any delivery was submitted. Failures are logged.
    """
    reminder_key = None
    claimed = False
    submitted = 0
    try:
        if event not in EVENTS:
            logger.error("Refusing to emit unknown webhook event %r", event)
            return False
        with get_session_factory()() as db:
            targets = [
                (webhook.id, webhook.url, _plain_secret(webhook))
                for webhook in db.scalars(select(Webhook).where(Webhook.enabled.is_(True)))
                if event in (webhook.events or [])
            ]
            if not targets:
                return False
            if event == "license.renewal_due":
                reminder_key = (data["license_id"], date.fromisoformat(data["renewal_date"]),
                                data["threshold_days"])
                if db.get(LicenseRenewalReminder, reminder_key) is not None:
                    return False
                db.add(LicenseRenewalReminder(
                    license_id=reminder_key[0], renewal_date=reminder_key[1],
                    threshold_days=reminder_key[2],
                ))
                # ponytail: in-process queue; a crash after claiming can lose a reminder.
                # Use a durable outbox if guaranteed delivery becomes necessary.
                try:
                    db.commit()
                    claimed = True
                except IntegrityError:
                    db.rollback()  # A concurrent check already claimed this reminder.
                    return False
        payload = _build_payload(event, data)
        body = json.dumps(payload, default=str).encode()
        for webhook_id, url, secret in targets:
            if wait:
                _deliver(webhook_id, url, secret, event, payload, body)
            else:
                _get_executor().submit(_deliver, webhook_id, url, secret, event, payload, body)
            submitted += 1
    except Exception:
        logger.exception("Webhook emit for %s failed", event)
        if claimed and submitted == 0:
            try:
                with get_session_factory()() as db:
                    reminder = db.get(LicenseRenewalReminder, reminder_key)
                    if reminder is not None:
                        db.delete(reminder)
                        db.commit()
            except Exception:
                logger.exception("Releasing renewal reminder claim failed")
    return submitted > 0


def send_test(webhook: Webhook) -> tuple[bool, str]:
    """Synchronously POST a test payload to one webhook (single attempt).

    Returns ``(ok, message)`` for an inline UI banner; no delivery row is
    recorded so the history only contains real events.
    """
    payload = _build_payload("test", {"webhook": webhook.name,
                                      "message": "Test delivery from Asset Manager."})
    body = json.dumps(payload, default=str).encode()
    headers = _headers("test", _plain_secret(webhook), body)
    try:
        response = httpx.post(webhook.url, content=body, headers=headers,
                              timeout=DELIVERY_TIMEOUT)
    except httpx.HTTPError as exc:
        return False, str(exc) or exc.__class__.__name__
    if 200 <= response.status_code < 300:
        return True, f"Delivered (HTTP {response.status_code})."
    return False, f"Endpoint responded with HTTP {response.status_code}."


# --- license.renewal_due daily check ------------------------------------------------


def _fired_renewal_thresholds(db: Session) -> set[tuple[int, date, int]]:
    return set(db.execute(select(
        LicenseRenewalReminder.license_id,
        LicenseRenewalReminder.renewal_date,
        LicenseRenewalReminder.threshold_days,
    ).join(License, License.id == LicenseRenewalReminder.license_id).where(
        License.renewal_date == LicenseRenewalReminder.renewal_date,
    )).tuples())


def check_license_renewals() -> int:
    """Daily job: emit ``license.renewal_due`` once per license renewal date and threshold.

    Fires for active, non-deleted licenses whose ``renewal_date`` is within
    60/30/7 days; dedupe is documented in the module docstring. Deliveries run
    on the module executor (NOT in the scheduler thread): a dead subscriber
    would otherwise stall APScheduler for up to ~3×(10s timeout + 25s backoff)
    per webhook. A durable claim precedes queueing, so pending deliveries also
    suppress duplicate checks. Returns the number of events submitted; never raises.
    """
    emitted = 0
    try:
        today = utcnow().date()
        with get_session_factory()() as db:
            licenses = db.scalars(
                select(License).where(
                    License.status == "active",
                    License.deleted_at.is_(None),
                    License.renewal_date.is_not(None),
                )
            ).all()
            fired = _fired_renewal_thresholds(db)
        for license_ in licenses:
            days_left = (license_.renewal_date - today).days
            if days_left < 0:
                continue
            for threshold in RENEWAL_THRESHOLDS:
                if days_left > threshold or (license_.id, license_.renewal_date, threshold) in fired:
                    continue
                sent = emit(
                    "license.renewal_due",
                    {
                        "license_id": license_.id,
                        "software_name": license_.software_name,
                        "renewal_date": license_.renewal_date.isoformat(),
                        "days_left": days_left,
                        "threshold_days": threshold,
                    },
                )
                if sent:
                    fired.add((license_.id, license_.renewal_date, threshold))
                    emitted += 1
    except Exception:
        logger.exception("License renewal webhook check failed")
    return emitted
