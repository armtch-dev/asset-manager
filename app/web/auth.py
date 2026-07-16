from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app.models import User
from app.services.auth import (
    PREAUTH_COOKIE,
    PREAUTH_MAX_ATTEMPTS,
    SESSION_COOKIE,
    clear_preauth_cookie,
    clear_session_cookie,
    resolve_preauth,
    resolve_session,
    set_preauth_cookie,
    set_session_cookie,
    verify_password,
    verify_totp,
)
from app.web import templates
from app.web.deps import DbSession

router = APIRouter()

# Flash-style messages carried across redirects by a known key (never raw text).
LOGIN_FLASH_MESSAGES = {
    "totp-restart": "Too many incorrect codes. Sign in again to restart verification.",
    "totp-expired": "Your verification window expired. Sign in again.",
}


@router.get("/login")
def login_page(request: Request, db: DbSession, flash: str | None = None) -> Response:
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie and resolve_session(db, cookie) is not None:
        return RedirectResponse("/", status_code=303)
    response = templates.TemplateResponse(
        request, "login.html", {"error": LOGIN_FLASH_MESSAGES.get(flash or "")}
    )
    # Landing back on the password step abandons any pending 2FA preauth.
    if request.cookies.get(PREAUTH_COOKIE):
        clear_preauth_cookie(response)
    return response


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
    if user.totp_enabled:
        # Password is only half the story: no session yet, just a short-lived preauth.
        response = RedirectResponse("/login/2fa", status_code=303)
        set_preauth_cookie(response, user)
        return response
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user)
    return response


@router.get("/login/2fa")
def login_2fa_page(request: Request, db: DbSession) -> Response:
    cookie = request.cookies.get(PREAUTH_COOKIE)
    resolved = resolve_preauth(db, cookie) if cookie else None
    if resolved is None:
        response = RedirectResponse("/login", status_code=303)
        clear_preauth_cookie(response)
        return response
    user, _attempts = resolved
    return templates.TemplateResponse(request, "login_2fa.html", {"email": user.email})


@router.post("/login/2fa")
def login_2fa_submit(
    request: Request,
    db: DbSession,
    code: Annotated[str, Form()] = "",
) -> Response:
    cookie = request.cookies.get(PREAUTH_COOKIE)
    resolved = resolve_preauth(db, cookie) if cookie else None
    if resolved is None:
        response = RedirectResponse("/login?flash=totp-expired", status_code=303)
        clear_preauth_cookie(response)
        return response
    user, attempts = resolved
    if verify_totp(user, code):
        response = RedirectResponse("/", status_code=303)
        clear_preauth_cookie(response)
        set_session_cookie(response, user)
        return response
    attempts += 1
    if attempts >= PREAUTH_MAX_ATTEMPTS:
        response = RedirectResponse("/login?flash=totp-restart", status_code=303)
        clear_preauth_cookie(response)
        return response
    response = templates.TemplateResponse(
        request,
        "login_2fa.html",
        {"email": user.email,
         "error": "That code is not valid. Check your authenticator app and try again."},
        status_code=401,
    )
    set_preauth_cookie(response, user, attempts)
    return response


@router.post("/logout")
def logout(request: Request) -> Response:
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response)
    return response
