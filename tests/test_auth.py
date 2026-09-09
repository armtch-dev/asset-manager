import pytest
from sqlalchemy import select

from app.models import User
from app.services import auth
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD


def test_login_success(client):
    response = client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200
    assert response.json() == {"email": ADMIN_EMAIL, "role": "admin"}
    assert "session" in response.cookies


def test_login_wrong_password(client):
    response = client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": "nope"}
    )
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["status"] == 401
    assert body["type"] == "about:blank"


def test_login_unknown_user(client):
    response = client.post(
        "/api/v1/auth/login", json={"email": "ghost@test.local", "password": "x"}
    )
    assert response.status_code == 401


def test_unauthenticated_request_gets_problem_401(client):
    response = client.get("/api/v1/assets")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert "WWW-Authenticate" in response.headers


def test_me_with_session(admin_client):
    response = admin_client.get("/api/v1/auth/me")
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "user"
    assert body["label"] == ADMIN_EMAIL
    assert body["role"] == "admin"


def test_me_with_token(viewer_client):
    response = viewer_client.get("/api/v1/auth/me")
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "token"
    assert body["role"] == "viewer"


def test_invalid_bearer_token_rejected(client):
    response = client.get("/api/v1/assets", headers={"Authorization": "Bearer not-a-token"})
    assert response.status_code == 401


def test_logout_clears_session(admin_client):
    assert admin_client.post("/api/v1/auth/logout").status_code == 200
    assert admin_client.get("/api/v1/auth/me").status_code == 401


def test_token_lifecycle(admin_client):
    created = admin_client.post("/api/v1/tokens", json={"name": "ci", "role": "admin"})
    assert created.status_code == 201
    body = created.json()
    assert body["token"]
    assert "token_hash" not in body

    listed = admin_client.get("/api/v1/tokens")
    assert listed.status_code == 200
    rows = listed.json()
    assert [row["name"] for row in rows] == ["ci"]
    assert all("token" not in row and "token_hash" not in row for row in rows)

    response = admin_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert response.json()["kind"] == "token"

    assert admin_client.delete(f"/api/v1/tokens/{body['id']}").status_code == 204
    assert admin_client.get("/api/v1/tokens").json() == []


def test_duplicate_token_name_409(admin_client):
    assert admin_client.post("/api/v1/tokens", json={"name": "dup"}).status_code == 201
    assert admin_client.post("/api/v1/tokens", json={"name": "dup"}).status_code == 409


def test_viewer_cannot_manage_tokens(viewer_client):
    assert viewer_client.get("/api/v1/tokens").status_code == 403
    assert viewer_client.post("/api/v1/tokens", json={"name": "x"}).status_code == 403


# --- Boot id: sessions/preauth invalidated on container restart --------------


def _boot_id_path():
    return auth.get_settings().data_dir / ".boot_id"


def _write_boot_id(value: str) -> None:
    """Simulate docker/entrypoint.sh writing a fresh boot id on container start."""
    _boot_id_path().write_text(value)
    auth._boot_id.cache_clear()


def _clear_boot_id_file() -> None:
    """Simulate local dev / test environments, where no entrypoint ever runs."""
    _boot_id_path().unlink(missing_ok=True)
    auth._boot_id.cache_clear()


@pytest.fixture(autouse=True)
def _reset_boot_id():
    """Every test starts and ends with no .boot_id file (falls back to "dev")."""
    _clear_boot_id_file()
    yield
    _clear_boot_id_file()


def test_boot_id_defaults_to_dev_sentinel_when_file_missing():
    assert auth._boot_id() == "dev"


def test_session_cookie_invalidated_by_boot_id_rotation(db):
    admin = db.scalars(select(User)).one()
    _write_boot_id("boot-a")
    cookie = auth._serializer().dumps({"uid": admin.id})
    assert auth.resolve_session(db, cookie) is not None

    # Simulate a container restart/update: entrypoint.sh overwrites .boot_id.
    _write_boot_id("boot-b")
    assert auth.resolve_session(db, cookie) is None


def test_session_survives_process_restart_without_container_restart(db):
    """Dev reloads (no entrypoint, no .boot_id file) must not log everyone out."""
    admin = db.scalars(select(User)).one()
    cookie = auth._serializer().dumps({"uid": admin.id})
    # Simulate the dev server reloading: cache cleared, but no boot file appears.
    auth._boot_id.cache_clear()
    assert auth.resolve_session(db, cookie) is not None


def test_preauth_cookie_invalidated_by_boot_id_rotation(db):
    admin = db.scalars(select(User)).one()
    admin.totp_enabled = True
    db.commit()

    _write_boot_id("boot-a")
    auth.begin_preauth(db, admin)
    cookie = auth.sign_preauth(admin)
    assert auth.resolve_preauth(db, cookie) is not None

    _write_boot_id("boot-b")
    assert auth.resolve_preauth(db, cookie) is None
