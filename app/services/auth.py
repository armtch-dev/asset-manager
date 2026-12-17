import base64
import hashlib
import io
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache

import pyotp
import qrcode
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.config import get_settings
from app.errors import problem
from app.integrations.base import decrypt_settings, encrypt_settings
from app.models import ApiToken, User, as_utc, utcnow

SESSION_COOKIE = "session"

PREAUTH_COOKIE = "preauth"
PREAUTH_MAX_AGE = 5 * 60  # seconds; a preauth cookie is only good for 5 minutes
PREAUTH_MAX_ATTEMPTS = 3

TOTP_ISSUER = "Asset Manager"
TOTP_INVALID_MESSAGE = "That code is not valid. Check your authenticator app and try again."

#: last_used_at is informational; refreshing it at most every 5 minutes keeps
#: chatty API automations from turning every request into a WAL write.
LAST_USED_REFRESH = timedelta(minutes=5)

_hasher = PasswordHasher()

#: Fallback used when "$DATA_DIR/.boot_id" doesn't exist (local dev, tests):
#: a stable value so the --reload dev server and the test suite don't log
#: everyone out on every process restart. Only docker/entrypoint.sh writes a
#: fresh random boot id on real container starts.
_DEV_BOOT_ID = "dev"


@lru_cache
def _boot_id() -> str:
    """Per-process boot id, read once from "$DATA_DIR/.boot_id".

    docker/entrypoint.sh writes a fresh random value there before launching
    uvicorn on every container start/update; every worker process reads the
    same file, so all workers agree on one id without any IPC. Mixed into the
    session/preauth serializer salts below, so a restart invalidates every
    outstanding cookie by making its signature fail to verify.

    Testing escape hatch: call ``_boot_id.cache_clear()`` (it's an
    ``lru_cache``) to force a re-read, e.g. after writing a new ``.boot_id``
    file to simulate a container restart mid-test.
    """
    boot_id_path = get_settings().data_dir / ".boot_id"
    try:
        return boot_id_path.read_text().strip() or _DEV_BOOT_ID
    except OSError:
        return _DEV_BOOT_ID


@dataclass
class Actor:
    kind: str  # "user" | "token"
    id: int
    label: str
    role: str


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def _serializer() -> URLSafeTimedSerializer:
    # Boot id is mixed into the salt so a container restart/update rotates it
    # and invalidates every session cookie signed under the previous boot.
    return URLSafeTimedSerializer(get_settings().secret_key, salt=f"session-{_boot_id()}")


def _session_max_age() -> int:
    return get_settings().session_ttl_hours * 3600


def _cookie_secure() -> bool:
    """Mark auth cookies Secure whenever the app is served over HTTPS."""
    return get_settings().base_url.strip().lower().startswith("https://")


def set_session_cookie(response: Response, user: User) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        _serializer().dumps({"uid": user.id}),
        max_age=_session_max_age(),
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", secure=_cookie_secure())


def resolve_session(db: Session, cookie_value: str) -> User | None:
    try:
        data = _serializer().loads(cookie_value, max_age=_session_max_age())
    except (BadSignature, SignatureExpired):
        return None
    user = db.get(User, data.get("uid"))
    if user is None or not user.is_active:
        return None
    return user


def user_actor(user: User) -> Actor:
    """Audit actor for a user account: full name when set, email otherwise."""
    return Actor(kind="user", id=user.id, label=user.full_name or user.email, role=user.role)


def change_password(db: Session, user: User, current_password: str, new_password: str) -> None:
    """Self-service password change: verify the current password, re-hash, audit.

    The session cookie only stores the user id, so existing sessions stay valid.
    """
    # Imported here: app.services.audit imports Actor from this module.
    from app.services.audit import build_diff, write_audit

    if not verify_password(user.password_hash, current_password):
        problem(400, "Current password is incorrect.")
    user.password_hash = hash_password(new_password)
    # Never log password material — only the fact that it changed.
    write_audit(db, user_actor(user), "update", "user", user.id,
                build_diff({}, {"password_changed": True}))
    db.commit()


def update_profile(db: Session, user: User, full_name: str | None) -> User:
    """Self-service profile update (full name only), audited when it changes."""
    from app.services.audit import build_diff, write_audit

    full_name = (full_name or "").strip() or None
    if full_name != user.full_name:
        diff = build_diff({"full_name": user.full_name}, {"full_name": full_name})
        user.full_name = full_name
        write_audit(db, user_actor(user), "update", "user", user.id, diff)
    db.commit()
    return user


# --- TOTP 2FA ----------------------------------------------------------------


def _stored_totp_secret(user: User) -> str | None:
    """Decrypt the stored TOTP secret (pending or confirmed); None when absent."""
    if not user.totp_secret_encrypted:
        return None
    return decrypt_settings(user.totp_secret_encrypted).get("secret")


def totp_provisioning(user: User, secret: str | None = None) -> tuple[str, str, str]:
    """Provisioning data for an authenticator app: (secret, otpauth URI, QR PNG base64).

    Generates a fresh secret unless one is passed (used to re-render a pending
    enrollment without rotating the secret underneath the user).
    """
    secret = secret or pyotp.random_base32()
    otpauth_uri = pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name=TOTP_ISSUER)
    image = qrcode.make(otpauth_uri)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return secret, otpauth_uri, base64.b64encode(buffer.getvalue()).decode()


def begin_totp_enrollment(db: Session, user: User) -> tuple[str, str, str]:
    """Start (or restart) enrollment: store a fresh pending secret, return provisioning.

    ``totp_enabled`` stays False until the user confirms with a valid code.
    """
    secret, otpauth_uri, qr_png_base64 = totp_provisioning(user)
    user.totp_secret_encrypted = encrypt_settings({"secret": secret})
    user.totp_enabled = False
    user.totp_confirmed_at = None
    user.totp_challenge = None
    user.totp_challenge_expires_at = None
    user.totp_attempts = 0
    db.commit()
    return secret, otpauth_uri, qr_png_base64


def pending_totp_provisioning(user: User) -> tuple[str, str, str] | None:
    """Provisioning data for an in-progress (unconfirmed) enrollment; None otherwise.

    Lets the enrollment card re-render after a wrong confirmation code without
    rotating the secret the user already scanned.
    """
    secret = _stored_totp_secret(user)
    if secret is None or user.totp_enabled:
        return None
    return totp_provisioning(user, secret)


def verify_totp(user: User, code: str) -> bool:
    """True when the code matches the user's stored secret (valid_window=1)."""
    secret = _stored_totp_secret(user)
    if secret is None or not code:
        return False
    return pyotp.TOTP(secret).verify(code.strip(), valid_window=1)


def confirm_totp(db: Session, user: User, code: str) -> None:
    """Confirm a pending enrollment with a valid code; enables 2FA and audits."""
    from app.services.audit import build_diff, write_audit

    if _stored_totp_secret(user) is None:
        problem(400, "No two-factor enrollment in progress. Start setup first.")
    if not verify_totp(user, code):
        problem(400, TOTP_INVALID_MESSAGE)
    user.totp_enabled = True
    user.totp_confirmed_at = utcnow()
    write_audit(db, user_actor(user), "update", "user", user.id,
                build_diff({"totp_enabled": False}, {"totp_enabled": True}))
    db.commit()


def disable_totp(db: Session, user: User, current_password: str, code: str) -> None:
    """Self-service disable: requires the current password AND a valid code."""
    from app.services.audit import build_diff, write_audit

    if not verify_password(user.password_hash, current_password):
        problem(400, "Current password is incorrect.")
    if not user.totp_enabled or not verify_totp(user, code):
        problem(400, TOTP_INVALID_MESSAGE)
    user.totp_secret_encrypted = None
    user.totp_enabled = False
    user.totp_confirmed_at = None
    user.totp_challenge = None
    user.totp_challenge_expires_at = None
    user.totp_attempts = 0
    write_audit(db, user_actor(user), "update", "user", user.id,
                build_diff({"totp_enabled": True}, {"totp_enabled": False}))
    db.commit()


def reset_totp(db: Session, target_user: User, actor: Actor) -> None:
    """Admin reset: clear all TOTP state so a locked-out user can re-enroll."""
    from app.services.audit import build_diff, write_audit

    was_enabled = target_user.totp_enabled
    target_user.totp_secret_encrypted = None
    target_user.totp_enabled = False
    target_user.totp_confirmed_at = None
    target_user.totp_challenge = None
    target_user.totp_challenge_expires_at = None
    target_user.totp_attempts = 0
    write_audit(db, actor, "update", "user", target_user.id,
                build_diff({"totp_enabled": was_enabled, "totp_reset": False},
                           {"totp_enabled": False, "totp_reset": True}))
    db.commit()


# --- Preauth cookie (password passed, TOTP still pending) ---------------------


def _preauth_serializer() -> URLSafeTimedSerializer:
    # Distinct salt so a preauth value can never be replayed as a session
    # cookie; boot id mixed in too, so a preauth cookie also dies on restart.
    return URLSafeTimedSerializer(get_settings().secret_key, salt=f"preauth-{_boot_id()}")


def begin_preauth(db: Session, user: User) -> None:
    """Share one fixed attempt window across web/API and password retries."""
    now = utcnow()
    db.execute(
        update(User).where(
            User.id == user.id,
            or_(User.totp_challenge_expires_at.is_(None), User.totp_challenge_expires_at <= now),
        ).values(
            totp_challenge=secrets.token_urlsafe(32),
            totp_challenge_expires_at=now + timedelta(seconds=PREAUTH_MAX_AGE),
            totp_attempts=0,
        ).execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(user)


def sign_preauth(user: User) -> str:
    return _preauth_serializer().dumps(
        {"uid": user.id, "purpose": "totp", "challenge": user.totp_challenge}
    )


def resolve_preauth(db: Session, cookie_value: str) -> tuple[User, int] | None:
    """Read the authoritative attempt count; a consumed/expired nonce is unusable."""
    try:
        data = _preauth_serializer().loads(cookie_value, max_age=PREAUTH_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or data.get("purpose") != "totp" or not data.get("challenge"):
        return None
    user = db.get(User, data.get("uid"))
    if (user is None or not user.is_active or not user.totp_enabled
            or user.totp_challenge != data["challenge"]
            or user.totp_challenge_expires_at is None
            or as_utc(user.totp_challenge_expires_at) <= utcnow()
            or user.totp_attempts >= PREAUTH_MAX_ATTEMPTS):
        return None
    return user, user.totp_attempts


def verify_login_totp(db: Session, user: User, code: str) -> bool:
    """Atomically consume one attempt (or the challenge on success)."""
    challenge = user.totp_challenge
    valid = verify_totp(user, code)
    values = {"totp_attempts": User.totp_attempts + 1}
    if valid:
        values.update(totp_challenge=None, totp_challenge_expires_at=None)
    result = db.execute(
        update(User).where(
            User.id == user.id, User.is_active.is_(True), User.totp_enabled.is_(True),
            User.totp_challenge == challenge, User.totp_challenge.is_not(None),
            User.totp_challenge_expires_at > utcnow(),
            User.totp_attempts < PREAUTH_MAX_ATTEMPTS,
            User.totp_secret_encrypted == user.totp_secret_encrypted,
        ).values(**values).execution_options(synchronize_session=False)
    )
    accepted = result.rowcount == 1
    db.commit()
    db.refresh(user)
    return accepted and valid


def set_preauth_cookie(response: Response, user: User) -> None:
    response.set_cookie(
        PREAUTH_COOKIE,
        sign_preauth(user),
        max_age=PREAUTH_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
    )


def clear_preauth_cookie(response: Response) -> None:
    response.delete_cookie(PREAUTH_COOKIE, httponly=True, samesite="lax", secure=_cookie_secure())


def _token_hash(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


def create_api_token(
    db: Session, name: str, role: str, expires_at: datetime | None
) -> tuple[ApiToken, str]:
    if db.scalar(select(ApiToken.id).where(ApiToken.name == name)) is not None:
        problem(409, f"An API token named {name!r} already exists.")
    plaintext = secrets.token_urlsafe(32)
    token = ApiToken(name=name, token_hash=_token_hash(plaintext), role=role, expires_at=expires_at)
    db.add(token)
    db.flush()
    return token, plaintext


def resolve_api_token(db: Session, plaintext: str) -> ApiToken | None:
    token = db.scalar(select(ApiToken).where(ApiToken.token_hash == _token_hash(plaintext)))
    if token is None:
        return None
    expires_at = token.expires_at
    if expires_at is not None and as_utc(expires_at) <= utcnow():
        return None
    # Refresh last_used_at only when stale: it is informational, and writing it
    # on every bearer request made API automation the busiest writer in the app.
    last_used = as_utc(token.last_used_at)  # SQLite round-trips as naive UTC
    now = utcnow()
    if last_used is None or now - last_used > LAST_USED_REFRESH:
        token.last_used_at = now
        db.commit()
    return token
