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

__all__ = [
    "TRUSTED_SCOPE_KEY",
    "TRUSTED_SCOPE_VALUE",
    "Actor",
    "AdminActor",
    "CurrentActor",
    "DbSession",
    "current_actor",
    "get_db",
    "require_admin",
]


#: ASGI scope key the /mcp connector sets on its in-process self-calls
#: (``app/mcp_server.py``). It lives in the server-side scope dict, never in
#: request headers, so nothing a client sends can set it; the value is a private
#: sentinel object, which cannot be produced from wire data at all.
TRUSTED_SCOPE_KEY = "asset_manager.mcp_inprocess"
TRUSTED_SCOPE_VALUE = object()


def _is_trusted_inprocess(request: Request) -> bool:
    return request.scope.get(TRUSTED_SCOPE_KEY) is TRUSTED_SCOPE_VALUE


def current_actor(request: Request, db: Annotated[Session, Depends(get_db)]) -> Actor:
    """Resolve the caller: bearer token (API or OAuth) first, then session cookie.

    A static **API token** (Admin -> API tokens) is accepted anywhere. An
    **OAuth access token** issued to a connected app (``app/services/oauth.py``)
    is accepted only on the connector's own in-process calls: the /mcp guard and
    tools re-enter this app with ``TRUSTED_SCOPE_KEY`` set in the ASGI scope, and
    that is the sole way to get it. Presented directly to the REST API the same
    token is treated like any other unknown bearer (401), so a connector grant
    reaches exactly the operations the MCP tools expose, not the whole API.
    On the trusted path it resolves to the human who approved the connector,
    with the role narrowed to ``viewer`` when the grant's scope is read-only.
    """
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        plaintext = authorization[7:].strip()
        token = resolve_api_token(db, plaintext)
        if token is not None:
            return Actor(kind="token", id=token.id, label=token.name, role=token.role)
        if _is_trusted_inprocess(request):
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
