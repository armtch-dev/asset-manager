import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("ADMIN_EMAIL", "admin@test.local")
os.environ.setdefault("ADMIN_PASSWORD", "admin-test-password")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="asset-manager-test-"))
# base.html renders the update-check footer on every page; default it off so the
# wider test suite never fires a real background GitHub request. test_updates.py
# flips it on per-test to exercise the enabled code paths.
os.environ.setdefault("UPDATE_CHECK", "false")

from app.db import build_engine, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import ApiToken, Base  # noqa: E402
from app.seed import seed_defaults  # noqa: E402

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
    seed_defaults(session)
    yield session
    session.close()
    # Wipe data between tests, keep schema.
    with engine.connect() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        conn.commit()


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
