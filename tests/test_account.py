"""Tests for the self-service /account page (profile, password, 2FA placeholder)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import AuditLog, User
from app.services.auth import hash_password
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

VIEWER_EMAIL = "account-viewer@test.local"
VIEWER_PASSWORD = "viewer-test-password"


def web_login(client: TestClient, email: str, password: str):
    return client.post(
        "/login", data={"email": email, "password": password}, follow_redirects=False
    )


@pytest.fixture()
def web_admin(client):
    response = web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303, response.text
    return client


@pytest.fixture()
def web_viewer(client, db):
    db.add(User(email=VIEWER_EMAIL, password_hash=hash_password(VIEWER_PASSWORD),
                role="viewer"))
    db.commit()
    viewer = TestClient(app)
    response = web_login(viewer, VIEWER_EMAIL, VIEWER_PASSWORD)
    assert response.status_code == 303, response.text
    return viewer


def user_id_for(db, email: str) -> int:
    return db.scalar(select(User.id).where(User.email == email))


def latest_user_audit(db, user_id: int) -> AuditLog | None:
    return db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "user", AuditLog.entity_id == user_id)
        .order_by(AuditLog.id.desc())
    ).first()


def test_anonymous_account_redirects_to_login(client):
    response = client.get("/account", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


@pytest.mark.parametrize("client_fixture", ["web_admin", "web_viewer"])
def test_account_page_renders_for_any_role(request, client_fixture):
    web_client = request.getfixturevalue(client_fixture)
    response = web_client.get("/account")
    assert response.status_code == 200
    assert "Profile" in response.text
    assert "Password" in response.text
    # 2FA placeholder (feature 13.4 replaces this section).
    assert "Two-factor authentication" in response.text
    assert "Not configured" in response.text
    assert "Set up 2FA" in response.text
    assert "Coming in this release" in response.text


@pytest.mark.parametrize("client_fixture,email", [
    ("web_admin", ADMIN_EMAIL),
    ("web_viewer", VIEWER_EMAIL),
])
def test_profile_name_update_persists_audits_and_shows_in_sidebar(
    request, db, client_fixture, email
):
    web_client = request.getfixturevalue(client_fixture)
    response = web_client.post("/account/profile", data={"full_name": "  Ada Lovelace  "})
    assert response.status_code == 200
    assert "Profile updated." in response.text

    db.expire_all()
    account = db.scalar(select(User).where(User.email == email))
    assert account.full_name == "Ada Lovelace"

    entry = latest_user_audit(db, account.id)
    assert entry is not None and entry.action == "update"
    assert entry.diff["after"] == {"full_name": "Ada Lovelace"}

    home = web_client.get("/")
    assert home.status_code == 200
    assert "Ada Lovelace" in home.text  # sidebar shows the full name...
    assert email in home.text  # ...with the email as the secondary line


def test_profile_page_prefills_current_name(web_admin, db):
    web_admin.post("/account/profile", data={"full_name": "Grace Hopper"})
    page = web_admin.get("/account")
    assert 'value="Grace Hopper"' in page.text


def test_audit_actor_prefers_full_name_after_it_is_set(web_admin, db):
    web_admin.post("/account/profile", data={"full_name": "Ada Lovelace"})
    response = web_admin.post("/account/password", data={
        "current_password": ADMIN_PASSWORD,
        "new_password": "fresh-password-123",
        "confirm_password": "fresh-password-123",
    })
    assert response.status_code == 200
    entry = latest_user_audit(db, user_id_for(db, ADMIN_EMAIL))
    assert entry.actor == "user:Ada Lovelace"


@pytest.mark.parametrize("client_fixture,email,password", [
    ("web_admin", ADMIN_EMAIL, ADMIN_PASSWORD),
    ("web_viewer", VIEWER_EMAIL, VIEWER_PASSWORD),
])
def test_password_change_happy_path(request, db, client_fixture, email, password):
    web_client = request.getfixturevalue(client_fixture)
    new_password = "brand-new-password-1"
    response = web_client.post("/account/password", data={
        "current_password": password,
        "new_password": new_password,
        "confirm_password": new_password,
    })
    assert response.status_code == 200
    assert "Password updated." in response.text
    assert new_password not in response.text  # never echoed back

    # The existing session stays valid.
    assert web_client.get("/account").status_code == 200

    stale = TestClient(app)
    assert web_login(stale, email, password).status_code == 401
    fresh = TestClient(app)
    assert web_login(fresh, email, new_password).status_code == 303

    entry = latest_user_audit(db, user_id_for(db, email))
    assert entry is not None and entry.action == "update"
    assert entry.diff["after"] == {"password_changed": True}
    assert new_password not in str(entry.diff)  # never log password material


def test_wrong_current_password_rejected_and_hash_unchanged(web_viewer, db):
    before_hash = db.scalar(
        select(User.password_hash).where(User.email == VIEWER_EMAIL)
    )
    response = web_viewer.post("/account/password", data={
        "current_password": "definitely-wrong",
        "new_password": "brand-new-password-1",
        "confirm_password": "brand-new-password-1",
    })
    assert response.status_code == 400
    assert "Current password is incorrect." in response.text

    db.expire_all()
    after_hash = db.scalar(select(User.password_hash).where(User.email == VIEWER_EMAIL))
    assert after_hash == before_hash
    assert latest_user_audit(db, user_id_for(db, VIEWER_EMAIL)) is None


def test_confirm_mismatch_rejected_and_hash_unchanged(web_viewer, db):
    before_hash = db.scalar(
        select(User.password_hash).where(User.email == VIEWER_EMAIL)
    )
    response = web_viewer.post("/account/password", data={
        "current_password": VIEWER_PASSWORD,
        "new_password": "brand-new-password-1",
        "confirm_password": "brand-new-password-2",
    })
    assert response.status_code == 422
    assert "New passwords do not match." in response.text

    db.expire_all()
    after_hash = db.scalar(select(User.password_hash).where(User.email == VIEWER_EMAIL))
    assert after_hash == before_hash


def test_short_new_password_rejected(web_viewer):
    response = web_viewer.post("/account/password", data={
        "current_password": VIEWER_PASSWORD,
        "new_password": "tiny",
        "confirm_password": "tiny",
    })
    assert response.status_code == 422
    assert "at least 8 characters" in response.text
