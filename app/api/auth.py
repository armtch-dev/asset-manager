from fastapi import APIRouter, Response
from sqlalchemy import select

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.errors import problem
from app.models import ApiToken, User
from app.schemas.auth import (
    ActorInfo,
    LoginRequest,
    LoginResponse,
    TokenCreate,
    TokenCreated,
    TokenRead,
)
from app.services.audit import build_diff, write_audit
from app.services.auth import (
    begin_preauth,
    clear_session_cookie,
    create_api_token,
    set_session_cookie,
    verify_login_totp,
    verify_password,
)

router = APIRouter()


@router.post("/auth/login", response_model=LoginResponse)
def login(payload: LoginRequest, response: Response, db: DbSession) -> LoginResponse:
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None or not user.is_active or not verify_password(user.password_hash, payload.password):
        problem(401, "Invalid email or password.")
    if user.totp_enabled:
        # Bearer API tokens are unaffected by 2FA; only the login endpoint enforces it.
        if not payload.totp_code:
            problem(401, "totp_required")
        begin_preauth(db, user)
        if not verify_login_totp(db, user, payload.totp_code):
            problem(401, "totp_invalid")
    set_session_cookie(response, user)
    return LoginResponse(email=user.email, role=user.role)


@router.post("/auth/logout")
def logout(response: Response, actor: CurrentActor) -> dict:
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/auth/me", response_model=ActorInfo)
def me(actor: CurrentActor) -> ActorInfo:
    return ActorInfo(kind=actor.kind, id=actor.id, label=actor.label, role=actor.role)


@router.get("/tokens", response_model=list[TokenRead])
def list_tokens(db: DbSession, actor: AdminActor) -> list[ApiToken]:
    return list(db.scalars(select(ApiToken).order_by(ApiToken.id.asc())).all())


@router.post("/tokens", response_model=TokenCreated, status_code=201)
def create_token(payload: TokenCreate, db: DbSession, actor: AdminActor) -> TokenCreated:
    token, plaintext = create_api_token(db, payload.name, payload.role, payload.expires_at)
    write_audit(
        db, actor, "create", "api_token", token.id,
        build_diff({}, {"name": token.name, "role": token.role, "expires_at": token.expires_at}),
    )
    db.commit()
    read = TokenCreated.model_validate({**TokenRead.model_validate(token).model_dump(),
                                        "token": plaintext})
    return read


@router.delete("/tokens/{token_id}", status_code=204)
def delete_token(token_id: int, db: DbSession, actor: AdminActor) -> None:
    token = db.get(ApiToken, token_id)
    if token is None:
        problem(404, f"API token {token_id} not found.")
    write_audit(
        db, actor, "delete", "api_token", token.id, build_diff({"name": token.name}, {})
    )
    db.delete(token)
    db.commit()
