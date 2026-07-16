from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app.models import User
from app.services.auth import (
    SESSION_COOKIE,
    clear_session_cookie,
    resolve_session,
    set_session_cookie,
    verify_password,
)
from app.web import templates
from app.web.deps import DbSession

router = APIRouter()


@router.get("/login")
def login_page(request: Request, db: DbSession) -> Response:
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie and resolve_session(db, cookie) is not None:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {})


@router.post("/login")
def login_submit(
    request: Request,
    db: DbSession,
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> Response:
    user = db.scalar(select(User).where(User.email == email.strip()))
    if user is None or not user.is_active or not verify_password(user.password_hash, password):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid email or password.", "email": email},
            status_code=401,
        )
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user)
    return response


@router.post("/logout")
def logout(request: Request) -> Response:
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response)
    return response
