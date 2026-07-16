"""Self-service account page: profile, password change, and TOTP 2FA.

Every authenticated role (viewer included) has full access to their own account.
The Security card handles 2FA enrollment (QR + code confirmation) and disable
in place via HTMX swaps of the #account-security target.
"""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import Response

from app.config import get_settings
from app.services.auth import (
    begin_totp_enrollment,
    change_password,
    confirm_totp,
    disable_totp,
    pending_totp_provisioning,
    update_profile,
)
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


def _security_response(
    request: Request, user, *, error: str | None = None, notice: str | None = None,
    enrollment: tuple[str, str, str] | None = None, status_code: int = 200,
) -> Response:
    context: dict = {
        "user": user, "error": error, "notice": notice,
        "session_ttl_hours": get_settings().session_ttl_hours,
    }
    if enrollment is not None:
        secret, otpauth_uri, qr_png_base64 = enrollment
        context.update(mode="enroll", secret=secret, otpauth_uri=otpauth_uri,
                       qr_png_base64=qr_png_base64)
    return templates.TemplateResponse(
        request, "partials/account_security.html", context, status_code=status_code,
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


@router.get("/2fa")
def security_card(request: Request, db: DbSession, user: WebUser) -> Response:
    """Default Security card state (also the Cancel target during enrollment)."""
    return _security_response(request, user)


@router.post("/2fa/setup")
def totp_setup(request: Request, db: DbSession, user: WebUser) -> Response:
    if user.totp_enabled:
        return _security_response(request, user,
                                  error="Two-factor authentication is already enabled.",
                                  status_code=409)
    enrollment = begin_totp_enrollment(db, user)
    return _security_response(request, user, enrollment=enrollment)


@router.post("/2fa/confirm")
def totp_confirm(
    request: Request,
    db: DbSession,
    user: WebUser,
    code: Annotated[str, Form()] = "",
) -> Response:
    try:
        confirm_totp(db, user, code)
    except HTTPException as exc:
        # Re-render the enrollment step (same secret/QR) with an inline error.
        enrollment = pending_totp_provisioning(user)
        return _security_response(request, user, error=str(exc.detail),
                                  enrollment=enrollment, status_code=exc.status_code)
    return _security_response(
        request, user, notice="2FA enabled. You will be asked for a code at sign-in."
    )


@router.post("/2fa/disable")
def totp_disable(
    request: Request,
    db: DbSession,
    user: WebUser,
    current_password: Annotated[str, Form()] = "",
    code: Annotated[str, Form()] = "",
) -> Response:
    try:
        disable_totp(db, user, current_password, code)
    except HTTPException as exc:
        return _security_response(request, user, error=str(exc.detail),
                                  status_code=exc.status_code)
    return _security_response(request, user, notice="Two-factor authentication disabled.")
