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
)

__all__ = ["Actor", "AdminActor", "CurrentActor", "DbSession", "current_actor", "get_db",
           "require_admin"]


def current_actor(request: Request, db: Annotated[Session, Depends(get_db)]) -> Actor:
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        token = resolve_api_token(db, authorization[7:].strip())
        if token is not None:
            return Actor(kind="token", id=token.id, label=token.name, role=token.role)
        problem(401, "Invalid or expired API token.", headers={"WWW-Authenticate": "Bearer"})
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        user = resolve_session(db, cookie)
        if user is not None:
            return Actor(kind="user", id=user.id, label=user.email, role=user.role)
    problem(401, "Authentication required.", headers={"WWW-Authenticate": "Bearer"})


def require_admin(actor: Annotated[Actor, Depends(current_actor)]) -> Actor:
    if actor.role != "admin":
        problem(403, "Admin role required for this operation.")
    return actor


DbSession = Annotated[Session, Depends(get_db)]
CurrentActor = Annotated[Actor, Depends(current_actor)]
AdminActor = Annotated[Actor, Depends(require_admin)]
