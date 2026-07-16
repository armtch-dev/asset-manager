"""Tests for first-run admin seeding (always-generated one-time password)."""

import logging
import re

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.models import Base, User
from app.seed import seed_defaults
from app.services.auth import verify_password


@pytest.fixture()
def fresh_session(engine):
    """A session against an empty schema (no pre-seeded admin)."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    _wipe(engine)
    yield session
    session.close()
    _wipe(engine)


def _wipe(engine):
    with engine.connect() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        conn.commit()


def _password_records(caplog):
    return [r for r in caplog.records if "password:" in r.getMessage()]


def test_fresh_db_creates_admin_and_logs_password_once(fresh_session, caplog):
    caplog.set_level(logging.WARNING, logger="app.seed")

    seed_defaults(fresh_session)

    admin = fresh_session.scalar(select(User))
    assert admin is not None
    assert admin.role == "admin"

    records = _password_records(caplog)
    assert len(records) == 1, "the one-time password must be logged exactly once"

    message = records[0].getMessage()
    match = re.search(r"password:\s+(\S+)", message)
    assert match, message
    logged_password = match.group(1)
    # The logged plaintext must actually be the account's password.
    assert verify_password(admin.password_hash, logged_password)


def test_second_call_creates_nothing_and_logs_nothing(fresh_session, caplog):
    seed_defaults(fresh_session)
    caplog.clear()
    caplog.set_level(logging.WARNING, logger="app.seed")

    seed_defaults(fresh_session)

    assert fresh_session.scalar(select(func.count()).select_from(User)) == 1
    assert _password_records(caplog) == []


def test_admin_email_respected(fresh_session, caplog, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_email", "custom-admin@example.com")
    caplog.set_level(logging.WARNING, logger="app.seed")

    seed_defaults(fresh_session)

    admin = fresh_session.scalar(select(User))
    assert admin.email == "custom-admin@example.com"
    assert "custom-admin@example.com" in _password_records(caplog)[0].getMessage()
