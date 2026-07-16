"""Web-route dependencies: session-cookie auth with redirect-to-login semantics."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import LoginRequiredError, problem
from app.models import User
from app.services.auth import SESSION_COOKIE, Actor, resolve_session

DbSession = Annotated[Session, Depends(get_db)]


def get_web_user(request: Request, db: DbSession) -> User:
    cookie = request.cookies.get(SESSION_COOKIE)
    user = resolve_session(db, cookie) if cookie else None
    if user is None:
        raise LoginRequiredError()
    return user


WebUser = Annotated[User, Depends(get_web_user)]


def get_web_admin(user: WebUser) -> User:
    if user.role != "admin":
        problem(403, "Admin role required for this operation.")
    return user


WebAdmin = Annotated[User, Depends(get_web_admin)]


def actor_for(user: User) -> Actor:
    return Actor(kind="user", id=user.id, label=user.email, role=user.role)
