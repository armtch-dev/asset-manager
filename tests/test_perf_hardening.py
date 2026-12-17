"""Tests for the July 2026 performance/hardening changes.

Covers: declared indexes, the sync engine preload/materialize rework (bounded
query counts, unchanged results), lowercase email normalization on every
Person write path, throttled ``ApiToken.last_used_at`` writes, the
single-scheduler file lock, the SQLite busy_timeout pragma, and the Secure
flag on auth cookies behind HTTPS.
"""

import fcntl
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event, inspect, select
from starlette.responses import Response

from app import scheduler as scheduler_module
from app.db import build_engine
from app.integrations import CONNECTORS, ExternalDevice, ExternalUser, encrypt_settings
from app.models import Asset, Integration, Person
from app.schemas.people import PersonCreate, PersonUpdate
from app.services import auth as auth_module
from app.services import people as people_service
from app.services.auth import Actor, create_api_token, resolve_api_token
from app.services.imports import _build_person
from app.services.sync import run_sync

ACTOR = Actor(kind="user", id=1, label="perf-tests", role="admin")


# --- Indexes ----------------------------------------------------------------------

EXPECTED_INDEXES = {
    "asset": {
        "ix_asset_status": ["status"],
        "ix_asset_category_id": ["category_id"],
        "ix_asset_deleted_at": ["deleted_at"],
        "ix_asset_location_id": ["location_id"],
        "ix_asset_company_id": ["company_id"],
    },
    "assignment": {
        "ix_assignment_asset_id_returned_at": ["asset_id", "returned_at"],
        "ix_assignment_person_id_returned_at": ["person_id", "returned_at"],
    },
    "audit_log": {
        "ix_audit_log_entity_type_entity_id": ["entity_type", "entity_id"],
    },
    "sync_run": {
        "ix_sync_run_integration_id": ["integration_id"],
    },
    "webhook_delivery": {
        "ix_webhook_delivery_webhook_id_created_at": ["webhook_id", "created_at"],
    },
}


def test_declared_indexes_exist_after_create_all(engine):
    inspector = inspect(engine)
    for table, expected in EXPECTED_INDEXES.items():
        indexes = {ix["name"]: list(ix["column_names"]) for ix in inspector.get_indexes(table)}
        for name, columns in expected.items():
            assert indexes.get(name) == columns, (
                f"{table}: expected index {name} on {columns}, found {indexes}"
            )


# --- SQLite pragmas ---------------------------------------------------------------


def test_sqlite_busy_timeout_pragma(tmp_path):
    engine = build_engine(f"sqlite:///{tmp_path / 'pragma.db'}")
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000
    finally:
        engine.dispose()


# --- Sync engine: preloaded maps + materialized fetches ----------------------------


class PerfConnector:
    provider = "fake-perf"

    def __init__(self):
        self.users: list[ExternalUser] = []
        self.devices: list[ExternalDevice] = []

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        return True, "ok"

    def fetch_users(self, settings: dict):
        yield from self.users

    def fetch_devices(self, settings: dict):
        yield from self.devices

    def pop_warnings(self) -> list[str]:
        return []


@pytest.fixture()
def perf_connector():
    connector = PerfConnector()
    CONNECTORS["fake-perf"] = connector
    yield connector
    CONNECTORS.pop("fake-perf", None)


@pytest.fixture()
def perf_integration(db, perf_connector):
    row = Integration(
        provider="fake-perf", name="Perf MDM", settings_encrypted=encrypt_settings({"k": "v"})
    )
    db.add(row)
    db.commit()
    return row


@contextmanager
def count_statements(engine):
    counts = {"select": 0, "total": 0}

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        counts["total"] += 1
        if statement.lstrip().lower().startswith("select"):
            counts["select"] += 1

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield counts
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)


def make_device(**overrides) -> ExternalDevice:
    data = {
        "external_id": "dev-1",
        "serial_number": "SN-001",
        "name": "perf-laptop",
        "hostname": "perf-laptop.local",
        "os": "macOS",
        "category_hint": "Laptop",
        "raw": {"id": "dev-1"},
    }
    data.update(overrides)
    return ExternalDevice(**data)


def test_sync_person_upserts_issue_bounded_queries(db, engine, perf_integration, perf_connector):
    n = 40
    for i in range(n):
        db.add(Person(full_name=f"Person {i}", email=f"user{i}@example.com"))
    db.commit()
    # Upstream reports the same people (mixed-case emails, unlinked external
    # ids) so every row exercises the email-fallback path — previously one
    # unindexable lower(email) full-table SELECT (plus one by-external-id
    # SELECT) per user.
    perf_connector.users = [
        ExternalUser(external_id=f"u-{i}", full_name=f"Person {i}",
                     email=f"USER{i}@Example.com")
        for i in range(n)
    ]

    with count_statements(engine) as counts:
        run = run_sync(db, perf_integration)

    assert run.status == "success"
    assert run.updated_count == n  # every person linked by email, case-insensitively
    linked = db.scalars(select(Person).where(Person.source == "fake-perf")).all()
    assert len(linked) == n
    assert all(person.external_id for person in linked)
    # Loose bound: the run does a fixed handful of SELECTs (preload maps,
    # reconcile scan, run bookkeeping) regardless of user count. Before the
    # preload this was >= 2 SELECTs per user (>= 80 here).
    assert counts["select"] <= 12, counts


def test_sync_results_unchanged_after_preload_rework(db, perf_integration, perf_connector):
    perf_connector.users = [
        ExternalUser(external_id="u-1", full_name="Ada Lovelace", email="Ada@Example.com",
                     department="Engineering")
    ]
    perf_connector.devices = [make_device()]

    first = run_sync(db, perf_integration)
    assert first.status == "success"
    assert first.created_count == 2
    assert first.error_count == 0

    person = db.scalar(select(Person).where(Person.external_id == "u-1"))
    assert person.email == "ada@example.com"  # sync stores emails lowercased
    assert person.source == "fake-perf"
    assert person.department == "Engineering"

    asset = db.scalar(select(Asset).where(Asset.external_id == "dev-1"))
    assert asset.serial_number == "SN-001"
    assert asset.name == "perf-laptop"
    assert asset.computer_detail is not None
    assert asset.computer_detail.hostname == "perf-laptop.local"

    # An unchanged second run resolves everything from the preloaded maps and
    # still counts both rows as skipped.
    second = run_sync(db, perf_integration)
    assert second.status == "success"
    assert second.created_count == 0
    assert second.updated_count == 0
    assert second.skipped_count == 2


# --- Lowercase email normalization --------------------------------------------------


def test_person_service_stores_email_lowercased(db):
    person = people_service.create_person(
        db, PersonCreate(full_name="Mixed Case", email="Mixed.Case@Example.COM"), ACTOR
    )
    assert person.email == "mixed.case@example.com"

    updated = people_service.update_person(
        db, person.id, PersonUpdate(email="Other.Address@EXAMPLE.com"), ACTOR
    )
    assert updated.email == "other.address@example.com"


def test_person_service_duplicate_email_check_is_case_insensitive(db):
    people_service.create_person(
        db, PersonCreate(full_name="Ada", email="ada@example.com"), ACTOR
    )
    with pytest.raises(HTTPException) as exc_info:
        people_service.create_person(
            db, PersonCreate(full_name="Copy", email="ADA@Example.com"), ACTOR
        )
    assert exc_info.value.status_code == 409


def test_import_builder_stores_email_lowercased(db):
    person = _build_person(
        db, PersonCreate(full_name="Import Case", email="Import.Case@Example.COM")
    )
    assert person.email == "import.case@example.com"


# --- ApiToken.last_used_at write throttle --------------------------------------------


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def test_api_token_last_used_at_writes_are_throttled(db, monkeypatch):
    token, plaintext = create_api_token(db, "perf-token", "viewer", None)
    db.commit()
    assert token.last_used_at is None

    t0 = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: t0)
    resolved = resolve_api_token(db, plaintext)
    assert _as_utc(resolved.last_used_at) == t0  # first use is written

    # Within the 5-minute window: the stale value is kept, no UPDATE issued.
    monkeypatch.setattr(auth_module, "utcnow", lambda: t0 + timedelta(minutes=2))
    resolved = resolve_api_token(db, plaintext)
    assert _as_utc(resolved.last_used_at) == t0

    # Past the window: refreshed.
    t1 = t0 + timedelta(minutes=6)
    monkeypatch.setattr(auth_module, "utcnow", lambda: t1)
    resolved = resolve_api_token(db, plaintext)
    assert _as_utc(resolved.last_used_at) == t1


# --- Scheduler single-worker file lock ------------------------------------------------


def _scheduler_settings(data_dir):
    return SimpleNamespace(environment="development", data_dir=data_dir)


def test_start_scheduler_declines_when_lock_is_held(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler_module, "get_settings", lambda: _scheduler_settings(tmp_path))
    # Simulate the winning worker: hold the flock on a separate descriptor.
    holder = (tmp_path / ".scheduler.lock").open("a")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert scheduler_module.start_scheduler() is None
        assert scheduler_module._scheduler is None
        assert scheduler_module._lock_file is None
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_scheduler_lock_acquire_conflict_and_release(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"  # also proves the lock helper creates data_dir
    monkeypatch.setattr(scheduler_module, "get_settings", lambda: _scheduler_settings(data_dir))

    assert scheduler_module._acquire_scheduler_lock() is True
    # While held, a competing descriptor (i.e. another worker) cannot take it.
    other = (data_dir / ".scheduler.lock").open("a")
    with pytest.raises(OSError):
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    other.close()

    # stop_scheduler releases the lock even when no scheduler was started.
    scheduler_module.stop_scheduler()
    assert scheduler_module._lock_file is None
    assert scheduler_module._acquire_scheduler_lock() is True
    scheduler_module.stop_scheduler()


# --- Secure cookie flag ----------------------------------------------------------------


def _auth_settings(base_url: str):
    return SimpleNamespace(secret_key="perf-test-secret", session_ttl_hours=1, base_url=base_url)


@pytest.mark.parametrize(
    ("base_url", "expect_secure"),
    [("https://assets.example.com", True), (" HTTPS://Assets.Example.com/", True),
     ("http://localhost:8080", False)],
)
def test_auth_cookies_secure_flag_follows_base_url(monkeypatch, base_url, expect_secure):
    monkeypatch.setattr(auth_module, "get_settings", lambda: _auth_settings(base_url))
    monkeypatch.setattr(auth_module, "_boot_id", lambda: "test-boot")
    user = SimpleNamespace(id=1, totp_challenge="test-challenge")

    response = Response()
    auth_module.set_session_cookie(response, user)
    auth_module.set_preauth_cookie(response, user)
    auth_module.clear_session_cookie(response)
    auth_module.clear_preauth_cookie(response)

    cookies = response.headers.getlist("set-cookie")
    assert len(cookies) == 4
    for header in cookies:
        assert ("secure" in header.lower()) is expect_secure, header
