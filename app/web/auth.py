from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app.models import User
from app.services.auth import (
    PREAUTH_COOKIE,
    PREAUTH_MAX_ATTEMPTS,
    SESSION_COOKIE,
    begin_preauth,
    clear_preauth_cookie,
    clear_session_cookie,
    resolve_preauth,
    resolve_session,
    set_preauth_cookie,
    set_session_cookie,
    verify_login_totp,
    verify_password,
)
from app.web import templates
from app.web.deps import DbSession

router = APIRouter()

# Flash-style messages carried across redirects by a known key (never raw text).
LOGIN_FLASH_MESSAGES = {
    "totp-restart": "Too many incorrect codes. Wait five minutes before signing in again.",
    "totp-expired": "Your verification window expired. Sign in again.",
}


def safe_next(value: str | None) -> str | None:
    """A same-origin destination to resume after sign-in, or None.

    Only a root-relative path is accepted ("/oauth/authorize?client_id=..."):
    anything carrying a scheme or an authority ("//evil.example",
    "https://evil.example", or the "/\\evil.example" some browsers normalize to
    a host) is discarded, so ``?next=`` can never bounce a freshly-authenticated
    user off this deployment.

    Added for the OAuth consent flow — /oauth/authorize sends anonymous visitors
    to /login?next=<the authorize URL> so approving a connector is one sign-in,
    not a dead end — but it is a general facility any web route may use.
    """
    if not value or not value.startswith("/"):
        return None
    if value.startswith(("//", "/\\")):
        return None
    return value


def _after_login(next_url: str | None) -> str:
    return safe_next(next_url) or "/"


def _with_next(path: str, next_url: str | None) -> str:
    """Append a validated ?next= to a login URL, preserving any existing query."""
    target = safe_next(next_url)
    if not target:
        return path
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}next={quote(target, safe='')}"


@router.get("/login")
def login_page(
    request: Request,
    db: DbSession,
    flash: str | None = None,
    next_url: Annotated[str | None, Query(alias="next")] = None,
) -> Response:
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie and resolve_session(db, cookie) is not None:
        return RedirectResponse(_after_login(next_url), status_code=303)
    response = templates.TemplateResponse(
        request,
        "login.html",
        {"error": LOGIN_FLASH_MESSAGES.get(flash or ""), "next_url": safe_next(next_url)},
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
    next_url: Annotated[str, Form(alias="next")] = "",
) -> Response:
    user = db.scalar(select(User).where(User.email == email.strip()))
    if user is None or not user.is_active or not verify_password(user.password_hash, password):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid email or password.", "email": email,
             "next_url": safe_next(next_url)},
            status_code=401,
        )
    if user.totp_enabled:
        # Password is only half the story: no session yet, just a short-lived preauth.
        # The destination rides along in the URL and is re-validated on use.
        begin_preauth(db, user)
        if user.totp_attempts >= PREAUTH_MAX_ATTEMPTS:
            response = RedirectResponse(
                _with_next("/login?flash=totp-restart", next_url), status_code=303
            )
            clear_preauth_cookie(response)
            return response
        response = RedirectResponse(_with_next("/login/2fa", next_url), status_code=303)
        set_preauth_cookie(response, user)
        return response
    response = RedirectResponse(_after_login(next_url), status_code=303)
    set_session_cookie(response, user)
    return response


@router.get("/login/2fa")
def login_2fa_page(
    request: Request,
    db: DbSession,
    next_url: Annotated[str | None, Query(alias="next")] = None,
) -> Response:
    cookie = request.cookies.get(PREAUTH_COOKIE)
    resolved = resolve_preauth(db, cookie) if cookie else None
    if resolved is None:
        response = RedirectResponse(_with_next("/login", next_url), status_code=303)
        clear_preauth_cookie(response)
        return response
    user, _attempts = resolved
    return templates.TemplateResponse(
        request, "login_2fa.html", {"email": user.email, "next_url": safe_next(next_url)}
    )


@router.post("/login/2fa")
def login_2fa_submit(
    request: Request,
    db: DbSession,
    code: Annotated[str, Form()] = "",
    next_url: Annotated[str, Form(alias="next")] = "",
) -> Response:
    cookie = request.cookies.get(PREAUTH_COOKIE)
    resolved = resolve_preauth(db, cookie) if cookie else None
    if resolved is None:
        response = RedirectResponse(
            _with_next("/login?flash=totp-expired", next_url), status_code=303
        )
        clear_preauth_cookie(response)
        return response
    user, _attempts = resolved
    if verify_login_totp(db, user, code):
        response = RedirectResponse(_after_login(next_url), status_code=303)
        clear_preauth_cookie(response)
        set_session_cookie(response, user)
        return response
    if user.totp_attempts >= PREAUTH_MAX_ATTEMPTS:
        response = RedirectResponse(
            _with_next("/login?flash=totp-restart", next_url), status_code=303
        )
        clear_preauth_cookie(response)
        return response
    response = templates.TemplateResponse(
        request,
        "login_2fa.html",
        {"email": user.email,
         "next_url": safe_next(next_url),
         "error": "That code is not valid. Check your authenticator app and try again."},
        status_code=401,
    )
    return response


@router.post("/logout")
def logout(request: Request, next_url: Annotated[str, Form(alias="next")] = "") -> Response:
    response = RedirectResponse(_with_next("/login", next_url), status_code=303)
    clear_session_cookie(response)
    return response
