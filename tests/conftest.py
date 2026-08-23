import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("ADMIN_EMAIL", "admin@test.local")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="asset-manager-test-"))
# base.html renders the update-check footer on every page; default it off so the
# wider test suite never fires a real background GitHub request. test_updates.py
# flips it on per-test to exercise the enabled code paths.
os.environ.setdefault("UPDATE_CHECK", "false")

from sqlalchemy import func, select

from app.db import build_engine, get_db
from app.main import app
from app.models import ApiToken, Base, User
from app.seed import seed_defaults
from app.services.auth import hash_password

ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "admin-test-password"


@pytest.fixture(scope="session")
def engine(tmp_path_factory):
    # CI sets TEST_DATABASE_URL to run the suite against Postgres as well.
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        url = f"sqlite:///{tmp_path_factory.mktemp('db') / 'test.db'}"
    engine = build_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture()
def db(engine):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    # The app no longer seeds a fixed admin password, so the test suite creates
    # the admin directly with known credentials. seed_defaults still runs (for
    # default categories) but must skip admin creation now that a user exists.
    session.add(
        User(email=ADMIN_EMAIL, password_hash=hash_password(ADMIN_PASSWORD), role="admin")
    )
    session.commit()
    seed_defaults(session)
    assert session.scalar(select(func.count()).select_from(User)) == 1
    yield session
    session.close()
    # Wipe data between tests, keep schema.
    with engine.connect() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        conn.commit()
    # The lookup-list cache (app/services/lookups) is process-global with a
    # 60s TTL; without a reset, a previous test's cached list would leak into
    # the next test's expectations after the wipe above.
    from app.services.lookups import invalidate_cache

    invalidate_cache()


@pytest.fixture()
def client(engine, db):
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    # Bypass lifespan (it would touch the real dev DB); tests seed via the db fixture.
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def admin_client(client):
    response = client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200, response.text
    return client


@pytest.fixture()
def viewer_client(client, db):
    import hashlib
    import secrets

    plaintext = secrets.token_urlsafe(32)
    db.add(
        ApiToken(
            name="viewer-token",
            token_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
            role="viewer",
        )
    )
    db.commit()
    viewer = TestClient(app)
    viewer.headers.update({"Authorization": f"Bearer {plaintext}"})
    yield viewer
