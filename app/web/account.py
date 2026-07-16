"""Self-service account page: profile, password change, and the 2FA placeholder.

Every authenticated role (viewer included) has full access to their own account.
The Security card only shows a "Not configured" placeholder here — TOTP
enrollment lands in feature 13.4 and replaces the placeholder in place.
"""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import Response

from app.config import get_settings
from app.services.auth import change_password, update_profile
from app.web import templates
from app.web.deps import DbSession, WebUser

router = APIRouter(prefix="/account")

# Matches the admin "set password" flow in app/web/admin.py.
PASSWORD_MIN_LENGTH = 8
FULL_NAME_MAX_LENGTH = 200


def _profile_response(
    request: Request, user, *, error: str | None = None, notice: str | None = None,
    status_code: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request, "partials/account_profile.html",
        {"user": user, "error": error, "notice": notice}, status_code=status_code,
    )


def _password_response(
    request: Request, user, *, error: str | None = None, notice: str | None = None,
    status_code: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request, "partials/account_password.html",
        {"user": user, "error": error, "notice": notice}, status_code=status_code,
    )


@router.get("")
def account_page(request: Request, db: DbSession, user: WebUser) -> Response:
    return templates.TemplateResponse(
        request, "account.html",
        {"user": user, "active_nav": "account",
         "session_ttl_hours": get_settings().session_ttl_hours},
    )


@router.post("/profile")
def profile_update(
    request: Request,
    db: DbSession,
    user: WebUser,
    full_name: Annotated[str, Form()] = "",
) -> Response:
    full_name = full_name.strip()
    if len(full_name) > FULL_NAME_MAX_LENGTH:
        return _profile_response(
            request, user, status_code=422,
            error=f"Full name must be {FULL_NAME_MAX_LENGTH} characters or fewer.",
        )
    update_profile(db, user, full_name or None)
    return _profile_response(request, user, notice="Profile updated.")


@router.post("/password")
def password_change(
    request: Request,
    db: DbSession,
    user: WebUser,
    current_password: Annotated[str, Form()] = "",
    new_password: Annotated[str, Form()] = "",
    confirm_password: Annotated[str, Form()] = "",
) -> Response:
    if len(new_password) < PASSWORD_MIN_LENGTH:
        return _password_response(
            request, user, status_code=422,
            error=f"New password must be at least {PASSWORD_MIN_LENGTH} characters.",
        )
    if new_password != confirm_password:
        return _password_response(request, user, error="New passwords do not match.",
                                  status_code=422)
    try:
        change_password(db, user, current_password, new_password)
    except HTTPException as exc:
        return _password_response(request, user, error=str(exc.detail),
                                  status_code=exc.status_code)
    return _password_response(
        request, user, notice="Password updated. You stay signed in on this device."
    )
