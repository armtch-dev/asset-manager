"""OAuth 2.1 authorization server for the /mcp connector.

The app issues its own credentials for connectors such as Claude. These
credentials are valid only for this deployment's MCP resource:

* **Public clients only.** A browser-launched connector cannot keep a secret, so
  there is no ``client_secret`` anywhere; PKCE with S256 is mandatory and is what
  actually binds a code to the client that asked for it.
* **Nothing stored in the clear.** Codes, access tokens and refresh tokens are
  kept as SHA-256 hashes, matching ``ApiToken``.
* **A "grant" is the (client, user) pair.** Refreshing rotates the row, so a
  chain of rows can belong to one authorization; grouping them by client+user is
  what "Connected apps" lists and what ``revoke_grant`` kills — including the
  standard theft mitigation where replaying a rotated refresh token revokes the
  whole grant instead of just failing.
* **Scopes are ``read`` and ``write``** (write implies read). The scope narrows
  the user: a ``read`` grant acts as a viewer no matter how privileged the human
  behind it is, so a connector can be given a read-only view of the inventory.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import OAuthClient, OAuthCode, OAuthToken, User, as_utc, utcnow
from app.services.auth import LAST_USED_REFRESH, Actor

#: Everything this authorization server understands. "write" implies "read".
SCOPES = ("read", "write")
DEFAULT_SCOPE = "read"

CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=60)

#: Audit entity type for a connected app (one entry per grant, not per token).
AUDIT_ENTITY = "oauth_grant"

SCOPE_DESCRIPTIONS = {
    "read": "Read your inventory, people directory and dashboard statistics.",
    "write": (
        "Read your inventory, people directory and dashboard statistics, and "
        "create, update, assign and return assets."
    ),
}


class OAuthError(Exception):
    """An OAuth protocol error, rendered as the RFC 6749 JSON/redirect shape.

    Deliberately *not* ``app.errors.problem``: the OAuth specs mandate
    ``{"error": ..., "error_description": ...}``, and a client that gets
    problem+json here simply fails to parse the failure.
    """

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(f"{error}: {description}")
        self.error = error
        self.description = description
        self.status = status


# --------------------------------------------------------------------------- #
# Hashing and secret generation
# --------------------------------------------------------------------------- #


def resource_url() -> str:
    return f"{get_settings().mcp_origin}/mcp"


def validate_resource(resources: list[str]) -> None:
    # Clients omitting resource target this deployment's only protected resource.
    if resources and resources != [resource_url()]:
        raise OAuthError("invalid_target", "Use the MCP resource URL advertised by this server.")


def _hash(plaintext: str) -> str:
    # Bind codes and both token types to this origin; never accept legacy unbound hashes.
    return hashlib.sha256(f"{resource_url()}\0{plaintext}".encode()).hexdigest()


def _secret() -> str:
    return secrets.token_urlsafe(32)


# --------------------------------------------------------------------------- #
# Scopes and roles
# --------------------------------------------------------------------------- #


def normalize_scope(requested: str | None) -> str:
    """Allow client-specific extras only alongside a supported scope."""
    wanted = set((requested or "").split())
    if not wanted:
        return DEFAULT_SCOPE
    if "write" in wanted:
        return "write"
    if "read" in wanted:
        return "read"
    raise OAuthError("invalid_scope", "Request read or write access.")


def consent_scope(requested: str, role: str) -> str:
    scope = normalize_scope(requested)
    return scope if role == "admin" else "read"


def effective_role(scope: str, user_role: str) -> str:
    """The role a grant acts with: never wider than the user's own."""
    return user_role if scope == "write" else "viewer"


# --------------------------------------------------------------------------- #
# Client registration (RFC 7591)
# --------------------------------------------------------------------------- #


def validate_redirect_uri(uri: str) -> None:
    """Accept https:// anywhere, http:// only on loopback.

    Loopback is how Claude Desktop and other native clients receive the code
    (they open a throwaway listener on 127.0.0.1); everything else must be TLS,
    because the code travels in the query string.
    """
    try:
        parts = urlsplit(uri)
        _ = parts.port  # Validate the port before displaying the callback host.
    except ValueError as exc:
        raise OAuthError("invalid_redirect_uri", "Invalid callback URL.") from exc
    if (parts.username is not None or "#" in uri or "\\" in uri or len(uri) > 500
            or any(c.isspace() or ord(c) < 32 for c in uri)):
        raise OAuthError("invalid_redirect_uri", "Invalid callback URL.")
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1"):
        return
    raise OAuthError(
        "invalid_redirect_uri",
        f"redirect_uri {uri!r} must use https://, or http:// on localhost/127.0.0.1.",
    )


def register_client(db: Session, client_name: str, redirect_uris: list[str]) -> OAuthClient:
    """Register a public client, or return the identical existing registration.

    Claude re-runs discovery (and therefore registration) whenever a connector is
    re-added or a workspace is re-synced. Deduping on the exact
    (name, redirect_uris) pair keeps that from growing a row per attempt while
    still treating any change to either as a genuinely new client.
    """
    client_name = (client_name or "").strip()[:200] or "MCP client"
    uris = [str(uri).strip() for uri in redirect_uris if str(uri).strip()]
    if not uris:
        raise OAuthError("invalid_redirect_uri", "At least one redirect_uri is required.")
    for uri in uris:
        validate_redirect_uri(uri)

    existing = db.scalars(select(OAuthClient).where(OAuthClient.client_name == client_name)).all()
    for candidate in existing:
        if list(candidate.redirect_uris or []) == uris:
            return candidate

    client = OAuthClient(client_id=_secret(), client_name=client_name, redirect_uris=uris)
    db.add(client)
    db.commit()
    return client


def get_client(db: Session, client_id: str) -> OAuthClient | None:
    if not client_id:
        return None
    return db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))


# --------------------------------------------------------------------------- #
# Authorization codes
# --------------------------------------------------------------------------- #


def create_authorization_code(
    db: Session,
    client: OAuthClient,
    user: User,
    *,
    scope: str,
    code_challenge: str,
    redirect_uri: str,
) -> str:
    """Mint a single-use code for an approved consent. Returns the plaintext."""
    from app.services.audit import build_diff, write_audit
    from app.services.auth import user_actor

    plaintext = _secret()
    db.add(
        OAuthCode(
            code_hash=_hash(plaintext),
            client_id=client.id,
            user_id=user.id,
            scope=scope,
            code_challenge=code_challenge,
            redirect_uri=redirect_uri,
            expires_at=utcnow() + CODE_TTL,
        )
    )
    write_audit(
        db, user_actor(user), "create", AUDIT_ENTITY, client.id,
        build_diff({}, {"client_name": client.client_name, "scope": scope}),
    )
    db.commit()
    return plaintext


def _verify_pkce(code_challenge: str, verifier: str) -> bool:
    """S256 only: BASE64URL(SHA256(verifier)) == challenge, unpadded."""
    if not verifier:
        return False
    digest = hashlib.sha256(verifier.encode("ascii", "ignore")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return secrets.compare_digest(computed, code_challenge)


# --------------------------------------------------------------------------- #
# Token issuance
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    scope: str
    expires_in: int


def _issue(db: Session, client_pk: int, user_id: int, scope: str) -> TokenPair:
    access, refresh = _secret(), _secret()
    now = utcnow()
    db.add(
        OAuthToken(
            access_token_hash=_hash(access),
            refresh_token_hash=_hash(refresh),
            client_id=client_pk,
            user_id=user_id,
            scope=scope,
            access_expires_at=now + ACCESS_TTL,
            refresh_expires_at=now + REFRESH_TTL,
        )
    )
    return TokenPair(access, refresh, scope, int(ACCESS_TTL.total_seconds()))


def exchange_code(
    db: Session,
    *,
    code: str,
    client_id: str,
    redirect_uri: str,
    code_verifier: str,
) -> TokenPair:
    """Trade an authorization code for a token pair (authorization_code grant).

    Enforces, in order: known client, known code, code belongs to that client,
    exact redirect_uri match, not already used, not expired, PKCE verifier
    matches. A code that was already redeemed is a replay — it and every token
    minted from that grant would be suspect, but since the code is single-use the
    correct minimal answer is ``invalid_grant``.
    """
    client = get_client(db, client_id)
    if client is None:
        raise OAuthError("invalid_client", "Unknown client_id.", status=401)

    row = db.scalar(select(OAuthCode).where(OAuthCode.code_hash == _hash(code or "")))
    if row is None or row.client_id != client.id:
        raise OAuthError("invalid_grant", "The authorization code is not valid.")
    if row.used:
        raise OAuthError("invalid_grant", "This authorization code has already been used.")
    if as_utc(row.expires_at) <= utcnow():
        raise OAuthError("invalid_grant", "The authorization code has expired; start again.")
    if row.redirect_uri != (redirect_uri or ""):
        raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request.")
    if not _verify_pkce(row.code_challenge, code_verifier or ""):
        raise OAuthError("invalid_grant", "PKCE verification failed (code_verifier mismatch).")

    row.used = True
    pair = _issue(db, row.client_id, row.user_id, row.scope)
    db.commit()
    return pair


def refresh(
    db: Session, *, refresh_token: str, client_id: str | None = None, scope: str | None = None,
) -> TokenPair:
    """Rotate a refresh token: invalidate the old row, issue a fresh pair.

    Replaying an already-rotated (or revoked) refresh token is the classic sign
    of a stolen token, so it revokes the entire grant rather than merely failing
    — the legitimate client is forced to re-consent, and the thief gets nothing.
    """
    row = db.scalar(
        select(OAuthToken).where(OAuthToken.refresh_token_hash == _hash(refresh_token or ""))
    )
    if row is None:
        raise OAuthError("invalid_grant", "The refresh token is not valid.")
    if client_id:
        client = get_client(db, client_id)
        if client is None or client.id != row.client_id:
            raise OAuthError("invalid_client", "Unknown client_id.", status=401)
    if row.revoked_at is not None:
        _revoke_rows(db, row.client_id, row.user_id)
        db.commit()
        raise OAuthError(
            "invalid_grant",
            "This refresh token was already used. The whole authorization has been "
            "revoked; sign in again to reconnect.",
        )
    if as_utc(row.refresh_expires_at) <= utcnow():
        raise OAuthError("invalid_grant", "The refresh token has expired; sign in again.")

    granted = normalize_scope(scope) if scope else row.scope
    if granted == "write" and row.scope != "write":
        raise OAuthError("invalid_scope", "Refresh cannot increase access.")
    row.revoked_at = utcnow()
    pair = _issue(db, row.client_id, row.user_id, granted)
    db.commit()
    return pair


# --------------------------------------------------------------------------- #
# Access-token resolution (used by app/api/deps.current_actor)
# --------------------------------------------------------------------------- #


def resolve_access_token(db: Session, plaintext: str) -> tuple[OAuthToken, User] | None:
    """(token row, user) for a live access token; None when it cannot be used.

    Mirrors ``resolve_api_token``: expiry and revocation are checked here, and
    ``last_used_at`` is only rewritten when it has gone stale so a chatty
    connector does not turn every request into a database write.
    """
    if not plaintext:
        return None
    row = db.scalar(
        select(OAuthToken).where(OAuthToken.access_token_hash == _hash(plaintext))
    )
    if row is None or row.revoked_at is not None:
        return None
    if as_utc(row.access_expires_at) <= utcnow():
        return None
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        return None

    last_used = as_utc(row.last_used_at)
    now = utcnow()
    if last_used is None or now - last_used > LAST_USED_REFRESH:
        row.last_used_at = now
        db.commit()
    return row, user


def access_token_actor(db: Session, plaintext: str) -> Actor | None:
    """Audit/permission actor for an OAuth bearer, or None if it is not one.

    The actor is the *human* who consented — audit entries read "user:Dana Ruiz",
    not "some connector" — but the role is narrowed by the grant's scope.
    """
    resolved = resolve_access_token(db, plaintext)
    if resolved is None:
        return None
    row, user = resolved
    return Actor(
        kind="user",
        id=user.id,
        label=user.full_name or user.email,
        role=effective_role(row.scope, user.role),
    )


# --------------------------------------------------------------------------- #
# Revocation and listing
# --------------------------------------------------------------------------- #


def _revoke_rows(db: Session, client_pk: int, user_id: int) -> int:
    """Mark every live token row of one grant revoked. Does not commit."""
    rows = db.scalars(
        select(OAuthToken).where(
            OAuthToken.client_id == client_pk,
            OAuthToken.user_id == user_id,
            OAuthToken.revoked_at.is_(None),
        )
    ).all()
    now = utcnow()
    for row in rows:
        row.revoked_at = now
    return len(rows)


def revoke_grant(db: Session, client_pk: int, user_id: int, actor: Actor) -> bool:
    """Revoke a connected app for one user. True when something was revoked."""
    from app.services.audit import build_diff, write_audit

    client = db.get(OAuthClient, client_pk)
    if client is None:
        return False
    revoked = _revoke_rows(db, client_pk, user_id)
    if revoked:
        write_audit(
            db, actor, "delete", AUDIT_ENTITY, client_pk,
            build_diff({"client_name": client.client_name, "user_id": user_id}, {}),
        )
    db.commit()
    return bool(revoked)


def revoke_token(db: Session, plaintext: str) -> bool:
    """RFC 7009: revoke by access *or* refresh token. True when one matched.

    Only the presented row is revoked, not the whole grant — the endpoint is a
    normal client operation ("I'm done with this token"), not theft detection.
    """
    token_hash = _hash(plaintext or "")
    row = db.scalar(
        select(OAuthToken).where(
            (OAuthToken.access_token_hash == token_hash)
            | (OAuthToken.refresh_token_hash == token_hash)
        )
    )
    if row is None:
        return False
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        db.commit()
    return True


@dataclass
class Grant:
    """One connected app, for the Admin -> API tokens -> Connected apps table."""

    client_pk: int
    client_name: str
    user_id: int
    user_label: str
    scope: str
    created_at: datetime
    last_used_at: datetime | None
    active: bool


def list_grants(db: Session) -> list[Grant]:
    """Every (client, user) grant ever issued, newest first.

    Rows are folded per grant: ``created_at`` is the first authorization,
    ``last_used_at`` the most recent API call across the whole rotation chain,
    and ``active`` means at least one un-revoked, un-expired refresh token
    remains (i.e. the connector can still reach the inventory).
    """
    rows = db.execute(
        select(OAuthToken, OAuthClient, User)
        .join(OAuthClient, OAuthClient.id == OAuthToken.client_id)
        .join(User, User.id == OAuthToken.user_id)
        .order_by(OAuthToken.id.asc())
    ).all()

    grants: dict[tuple[int, int], Grant] = {}
    now = utcnow()
    for token, client, user in rows:
        key = (client.id, user.id)
        live = token.revoked_at is None and as_utc(token.refresh_expires_at) > now
        grant = grants.get(key)
        if grant is None:
            grants[key] = Grant(
                client_pk=client.id,
                client_name=client.client_name,
                user_id=user.id,
                user_label=user.full_name or user.email,
                scope=token.scope,
                created_at=token.created_at,
                last_used_at=token.last_used_at,
                active=live,
            )
            continue
        # A read-only reconnection does not revoke another session's write grant.
        if not grant.active or (live and token.scope == "write"):
            grant.scope = token.scope
        grant.active = grant.active or live
        if token.last_used_at is not None and (
            grant.last_used_at is None or token.last_used_at > grant.last_used_at
        ):
            grant.last_used_at = token.last_used_at
    return sorted(grants.values(), key=lambda grant: grant.created_at, reverse=True)
