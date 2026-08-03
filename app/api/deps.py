from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import problem
from app.services.auth import (
    SESSION_COOKIE,
    Actor,
    resolve_api_token,
    resolve_session,
    user_actor,
)
from app.services.oauth import access_token_actor

__all__ = ["Actor", "AdminActor", "CurrentActor", "DbSession", "current_actor", "get_db",
           "require_admin"]


def current_actor(request: Request, db: Annotated[Session, Depends(get_db)]) -> Actor:
    """Resolve the caller: bearer token (API or OAuth) first, then session cookie.

    Two kinds of bearer are accepted. A static **API token** (Admin -> API
    tokens) is tried first and is the long-standing path. Failing that the value
    is tried as an **OAuth access token** issued to a connected app
    (``app/services/oauth.py``), which resolves to the human who approved the
    connector, with the role narrowed to ``viewer`` when the grant's scope is
    read-only.

    OAuth bearers are only *expected* to arrive via /mcp, but nothing here
    restricts them to it: they are technically valid credentials for the whole
    REST API. That is deliberate and safe — an OAuth token is a narrower thing
    than an API token (it is bound to one user, expires in an hour, is revocable
    from Admin -> API tokens -> Connected apps, and can be scope-limited to
    read-only), so accepting one wherever an API token works widens nothing.
    Keeping it in this single function is also what makes /mcp work at all: the
    MCP guard authenticates by self-calling ``GET /api/v1/auth/me`` and the tools
    forward the same header, so every self-call, role check and audit entry
    follows from this one resolution.
    """
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        plaintext = authorization[7:].strip()
        token = resolve_api_token(db, plaintext)
        if token is not None:
            return Actor(kind="token", id=token.id, label=token.name, role=token.role)
        oauth_actor = access_token_actor(db, plaintext)
        if oauth_actor is not None:
            return oauth_actor
        problem(401, "Invalid or expired API token.", headers={"WWW-Authenticate": "Bearer"})
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        user = resolve_session(db, cookie)
        if user is not None:
            return user_actor(user)
    problem(401, "Authentication required.", headers={"WWW-Authenticate": "Bearer"})


def require_admin(actor: Annotated[Actor, Depends(current_actor)]) -> Actor:
    if actor.role != "admin":
        problem(403, "Admin role required for this operation.")
    return actor


DbSession = Annotated[Session, Depends(get_db)]
CurrentActor = Annotated[Actor, Depends(current_actor)]
AdminActor = Annotated[Actor, Depends(require_admin)]
