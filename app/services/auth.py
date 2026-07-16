import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.config import get_settings
from app.errors import problem
from app.models import ApiToken, User, utcnow

SESSION_COOKIE = "session"

_hasher = PasswordHasher()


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
    return URLSafeTimedSerializer(get_settings().secret_key, salt="session")


def _session_max_age() -> int:
    return get_settings().session_ttl_hours * 3600


def set_session_cookie(response: Response, user: User) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        _serializer().dumps({"uid": user.id}),
        max_age=_session_max_age(),
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax")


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
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= utcnow():
            return None
    token.last_used_at = utcnow()
    db.commit()
    return token
