"""TOTP 2FA tests: service layer, web login flow, API login, and the account card."""

import time

import pyotp
import pytest
from fastapi.exceptions import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.integrations.base import decrypt_settings
from app.models import ApiToken, AuditLog, User
from app.services.auth import (
    Actor,
    begin_totp_enrollment,
    confirm_totp,
    disable_totp,
    hash_password,
    reset_totp,
    verify_totp,
)
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

VIEWER_EMAIL = "totp-viewer@test.local"
VIEWER_PASSWORD = "viewer-test-password"


def get_user(db, email: str) -> User:
    db.expire_all()
    return db.scalar(select(User).where(User.email == email))


def enable_totp(db, email: str) -> str:
    """Enroll + confirm via the service layer; returns the shared secret."""
    user = get_user(db, email)
    secret, _uri, _qr = begin_totp_enrollment(db, user)
    confirm_totp(db, user, pyotp.TOTP(secret).now())
    return secret


def valid_code(secret: str) -> str:
    return pyotp.TOTP(secret).now()


def wrong_code(secret: str) -> str:
    """A 6-digit code guaranteed invalid for the current ±1 step window."""
    totp = pyotp.TOTP(secret)
    now = time.time()
    valid = {totp.at(now, offset) for offset in (-2, -1, 0, 1, 2)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)


def stored_secret(db, email: str) -> str:
    user = get_user(db, email)
    return decrypt_settings(user.totp_secret_encrypted)["secret"]


def latest_user_audit(db, user_id: int) -> AuditLog | None:
    return db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "user", AuditLog.entity_id == user_id)
        .order_by(AuditLog.id.desc())
    ).first()


def web_login(client: TestClient, email: str, password: str):
    return client.post(
        "/login", data={"email": email, "password": password}, follow_redirects=False
    )


@pytest.fixture()
def viewer_user(db):
    db.add(User(email=VIEWER_EMAIL, password_hash=hash_password(VIEWER_PASSWORD),
                role="viewer"))
    db.commit()
    return get_user(db, VIEWER_EMAIL)


# --- Service layer ------------------------------------------------------------


def test_enrollment_and_confirm_happy_path(db):
    user = get_user(db, ADMIN_EMAIL)
    secret, uri, qr_b64 = begin_totp_enrollment(db, user)
    assert user.totp_enabled is False  # pending until confirmed
    assert user.totp_secret_encrypted and secret not in user.totp_secret_encrypted
    assert uri.startswith("otpauth://totp/") and "Asset%20Manager" in uri
    assert ADMIN_EMAIL.replace("@", "%40") in uri  # account name, URL-encoded
    assert len(qr_b64) > 100  # a real base64 PNG payload

    confirm_totp(db, user, pyotp.TOTP(secret).now())
    db.expire_all()
    user = get_user(db, ADMIN_EMAIL)
    assert user.totp_enabled is True
    assert user.totp_confirmed_at is not None
    assert verify_totp(user, pyotp.TOTP(secret).now())

    entry = latest_user_audit(db, user.id)
    assert entry.action == "update"
    assert entry.diff["after"] == {"totp_enabled": True}


def test_confirm_with_wrong_code_rejected(db):
    user = get_user(db, ADMIN_EMAIL)
    secret, _, _ = begin_totp_enrollment(db, user)
    with pytest.raises(HTTPException) as exc:
        confirm_totp(db, user, wrong_code(secret))
    assert exc.value.status_code == 400
    assert user.totp_enabled is False


def test_confirm_without_enrollment_rejected(db):
    user = get_user(db, ADMIN_EMAIL)
    with pytest.raises(HTTPException) as exc:
        confirm_totp(db, user, "123456")
    assert exc.value.status_code == 400


def test_disable_requires_password_and_code(db):
    secret = enable_totp(db, ADMIN_EMAIL)
    user = get_user(db, ADMIN_EMAIL)

    with pytest.raises(HTTPException) as exc:
        disable_totp(db, user, "wrong-password", valid_code(secret))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        disable_totp(db, user, ADMIN_PASSWORD, wrong_code(secret))
    assert exc.value.status_code == 400
    assert user.totp_enabled is True

    disable_totp(db, user, ADMIN_PASSWORD, valid_code(secret))
    user = get_user(db, ADMIN_EMAIL)
    assert user.totp_enabled is False
    assert user.totp_secret_encrypted is None
    assert user.totp_confirmed_at is None
    entry = latest_user_audit(db, user.id)
    assert entry.diff["after"] == {"totp_enabled": False}


def test_reset_totp_clears_fields_and_audits(db, viewer_user):
    enable_totp(db, VIEWER_EMAIL)
    admin_actor = Actor(kind="user", id=999, label="Admin", role="admin")
    target = get_user(db, VIEWER_EMAIL)
    reset_totp(db, target, admin_actor)

    target = get_user(db, VIEWER_EMAIL)
    assert target.totp_enabled is False
    assert target.totp_secret_encrypted is None
    assert target.totp_confirmed_at is None
    entry = latest_user_audit(db, target.id)
    assert entry.actor == "user:Admin"
    assert entry.diff["after"]["totp_reset"] is True


# --- Web login flow -----------------------------------------------------------


def test_web_login_totp_full_flow(client, db):
    secret = enable_totp(db, ADMIN_EMAIL)

    response = web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303
    assert response.headers["location"] == "/login/2fa"
    assert not client.cookies.get("session")  # no session until the code passes
    assert client.cookies.get("preauth")

    # With only a preauth cookie, protected pages still bounce to /login.
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 303
    assert home.headers["location"] == "/login"

    page = client.get("/login/2fa")
    assert page.status_code == 200
    assert "Verification code" in page.text
    assert "Back to sign in" in page.text

    response = client.post("/login/2fa", data={"code": valid_code(secret)},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert client.cookies.get("session")
    assert not client.cookies.get("preauth")

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "Dashboard" in dashboard.text


def test_web_login_wrong_code_three_times_invalidates_preauth(client, db):
    secret = enable_totp(db, ADMIN_EMAIL)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    bad = wrong_code(secret)

    for _ in range(2):
        response = client.post("/login/2fa", data={"code": bad}, follow_redirects=False)
        assert response.status_code == 401
        assert "not valid" in response.text
        assert client.cookies.get("preauth")  # remains valid with the server-side attempt count
        assert not client.cookies.get("session")

    response = client.post("/login/2fa", data={"code": bad}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?flash=totp-restart"
    assert not client.cookies.get("preauth")

    login = client.get(response.headers["location"])
    assert "Too many incorrect codes" in login.text

    # Even a now-correct code is useless without a preauth cookie.
    response = client.post("/login/2fa", data={"code": valid_code(secret)},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    assert not client.cookies.get("session")


def test_web_login_2fa_page_without_preauth_redirects(client, db):
    response = client.get("/login/2fa", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_web_login_expired_preauth_redirects_to_login(client, db, monkeypatch):
    secret = enable_totp(db, ADMIN_EMAIL)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    monkeypatch.setattr("app.services.auth.PREAUTH_MAX_AGE", -1)

    page = client.get("/login/2fa", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/login"

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    response = client.post("/login/2fa", data={"code": valid_code(secret)},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?flash=totp-expired"
    assert not client.cookies.get("session")


def test_web_login_without_totp_unchanged(client, db, viewer_user):
    """Regression: users without 2FA sign straight in, no preauth involved."""
    response = web_login(client, VIEWER_EMAIL, VIEWER_PASSWORD)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert client.cookies.get("session")
    assert not client.cookies.get("preauth")
    assert client.get("/").status_code == 200


def test_back_to_sign_in_clears_preauth(client, db):
    enable_totp(db, ADMIN_EMAIL)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert client.cookies.get("preauth")
    login = client.get("/login")
    assert login.status_code == 200
    assert not client.cookies.get("preauth")


# --- API login ----------------------------------------------------------------


def test_api_login_totp_required_and_invalid(client, db):
    secret = enable_totp(db, ADMIN_EMAIL)

    response = client.post("/api/v1/auth/login",
                           json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    assert response.status_code == 401
    assert response.json()["detail"] == "totp_required"
    assert "session" not in response.cookies

    response = client.post(
        "/api/v1/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD,
              "totp_code": wrong_code(secret)},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "totp_invalid"

    response = client.post(
        "/api/v1/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD,
              "totp_code": valid_code(secret)},
    )
    assert response.status_code == 200
    assert response.json() == {"email": ADMIN_EMAIL, "role": "admin"}
    assert "session" in response.cookies
    assert client.get("/api/v1/auth/me").status_code == 200


def test_api_bearer_token_unaffected_by_totp(client, db):
    import hashlib
    import secrets as pysecrets

    enable_totp(db, ADMIN_EMAIL)
    plaintext = pysecrets.token_urlsafe(32)
    db.add(ApiToken(name="totp-bypass-check",
                    token_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
                    role="admin"))
    db.commit()

    response = client.get("/api/v1/auth/me",
                          headers={"Authorization": f"Bearer {plaintext}"})
    assert response.status_code == 200
    assert response.json()["kind"] == "token"


# --- Account page (HTMX card) ---------------------------------------------------


@pytest.fixture()
def web_admin(client):
    response = web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303, response.text
    return client


def test_account_enroll_confirm_and_disable_flow(web_admin, db):
    setup = web_admin.post("/account/2fa/setup")
    assert setup.status_code == 200
    assert "data:image/png;base64," in setup.text
    secret = stored_secret(db, ADMIN_EMAIL)
    assert secret in setup.text  # manual-entry key shown
    assert "Confirm" in setup.text

    confirmed = web_admin.post("/account/2fa/confirm", data={"code": valid_code(secret)})
    assert confirmed.status_code == 200
    assert "2FA enabled" in confirmed.text
    assert "Enabled since" in confirmed.text
    user = get_user(db, ADMIN_EMAIL)
    assert user.totp_enabled is True

    # The full account page now renders the enabled state.
    page = web_admin.get("/account")
    assert "Enabled since" in page.text
    assert "Not configured" not in page.text

    disabled = web_admin.post(
        "/account/2fa/disable",
        data={"current_password": ADMIN_PASSWORD, "code": valid_code(secret)},
    )
    assert disabled.status_code == 200
    assert "Two-factor authentication disabled." in disabled.text
    assert "Not configured" in disabled.text
    user = get_user(db, ADMIN_EMAIL)
    assert user.totp_enabled is False and user.totp_secret_encrypted is None


def test_account_confirm_wrong_code_keeps_same_secret(web_admin, db):
    web_admin.post("/account/2fa/setup")
    secret = stored_secret(db, ADMIN_EMAIL)

    response = web_admin.post("/account/2fa/confirm", data={"code": wrong_code(secret)})
    assert response.status_code == 400
    assert "not valid" in response.text
    assert "data:image/png;base64," in response.text  # still on the enroll step
    assert secret in response.text  # same secret — not rotated by the failure

    confirmed = web_admin.post("/account/2fa/confirm", data={"code": valid_code(secret)})
    assert confirmed.status_code == 200
    assert "Enabled since" in confirmed.text


def test_account_disable_wrong_password_rejected(web_admin, db):
    web_admin.post("/account/2fa/setup")
    secret = stored_secret(db, ADMIN_EMAIL)
    web_admin.post("/account/2fa/confirm", data={"code": valid_code(secret)})

    response = web_admin.post(
        "/account/2fa/disable",
        data={"current_password": "wrong", "code": valid_code(secret)},
    )
    assert response.status_code == 400
    assert "Current password is incorrect." in response.text
    assert get_user(db, ADMIN_EMAIL).totp_enabled is True


def test_account_enroll_cancel_returns_default_card(web_admin, db):
    web_admin.post("/account/2fa/setup")
    response = web_admin.get("/account/2fa")
    assert response.status_code == 200
    assert "Not configured" in response.text
    assert "Set up 2FA" in response.text


def test_account_setup_when_already_enabled_409(web_admin, db):
    enable_totp(db, ADMIN_EMAIL)
    response = web_admin.post("/account/2fa/setup")
    assert response.status_code == 409
    assert "already enabled" in response.text


def test_admin_reset_2fa_via_web(client, db, viewer_user):
    secret = enable_totp(db, viewer_user.email)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)

    response = client.post(f"/admin/users/{viewer_user.id}/reset-2fa")
    assert response.status_code == 200
    assert f"2FA reset for {viewer_user.email}" in response.text

    db.expire_all()
    target = get_user(db, viewer_user.email)
    assert target.totp_enabled is False
    assert target.totp_secret_encrypted is None

    # User can log in again with password alone.
    fresh = web_login(client, viewer_user.email, VIEWER_PASSWORD)
    assert fresh.status_code == 303
    assert fresh.headers["location"] == "/"
    assert secret  # silence unused warning; old secret no longer relevant


def test_saved_preauth_cookie_cannot_reset_attempts(client, db):
    secret = enable_totp(db, ADMIN_EMAIL)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    original = client.cookies.get("preauth")
    for _ in range(3):
        client.cookies.set("preauth", original)
        client.post("/login/2fa", data={"code": wrong_code(secret)}, follow_redirects=False)
    client.cookies.set("preauth", original)
    response = client.post("/login/2fa", data={"code": valid_code(secret)},
                           follow_redirects=False)
    assert response.headers["location"].startswith("/login")
    assert not client.cookies.get("session")


def test_successful_preauth_is_single_use(client, db):
    secret = enable_totp(db, ADMIN_EMAIL)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    original = client.cookies.get("preauth")
    client.post("/login/2fa", data={"code": valid_code(secret)}, follow_redirects=False)
    client.cookies.clear()
    client.cookies.set("preauth", original)
    response = client.post("/login/2fa", data={"code": valid_code(secret)},
                           follow_redirects=False)
    assert response.headers["location"].startswith("/login")
    assert not client.cookies.get("session")


def test_api_and_password_retries_share_totp_attempt_budget(client, db):
    secret = enable_totp(db, ADMIN_EMAIL)
    credentials = {"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    for _ in range(3):
        response = client.post("/api/v1/auth/login",
                               json={**credentials, "totp_code": wrong_code(secret)})
        assert response.status_code == 401
    response = client.post("/api/v1/auth/login",
                           json={**credentials, "totp_code": valid_code(secret)})
    assert response.status_code == 401
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    response = client.post("/login/2fa", data={"code": valid_code(secret)},
                           follow_redirects=False)
    assert response.headers["location"].startswith("/login")
    assert not client.cookies.get("session")



def test_expired_server_window_allows_a_fresh_challenge(client, db):
    from datetime import timedelta

    from app.models import utcnow

    secret = enable_totp(db, ADMIN_EMAIL)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    old_cookie = client.cookies.get("preauth")
    user = get_user(db, ADMIN_EMAIL)
    user.totp_challenge_expires_at = utcnow() - timedelta(seconds=1)
    user.totp_attempts = 3
    db.commit()
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    fresh_cookie = client.cookies.get("preauth")
    assert fresh_cookie != old_cookie
    client.cookies.clear()
    client.cookies.set("preauth", old_cookie)
    client.post("/login/2fa", data={"code": valid_code(secret)}, follow_redirects=False)
    assert not client.cookies.get("session")
    client.cookies.clear()
    client.cookies.set("preauth", fresh_cookie)
    client.post("/login/2fa", data={"code": valid_code(secret)}, follow_redirects=False)
    assert client.cookies.get("session")


def test_concurrent_totp_requests_cannot_exceed_budget(db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from app.services.auth import begin_preauth, verify_login_totp

    secret = enable_totp(db, ADMIN_EMAIL)
    user = get_user(db, ADMIN_EMAIL)
    begin_preauth(db, user)
    user_id = user.id
    engine = db.get_bind()
    barrier = Barrier(6)
    bad = wrong_code(secret)

    def attempt():
        with Session(engine) as session:
            stale_user = session.get(User, user_id)
            barrier.wait(timeout=5)
            return verify_login_totp(session, stale_user, bad)

    with ThreadPoolExecutor(max_workers=6) as executor:
        assert list(executor.map(lambda _: attempt(), range(6))) == [False] * 6
    user = get_user(db, ADMIN_EMAIL)
    assert user.totp_attempts == 3
    assert not verify_login_totp(db, user, valid_code(secret))
