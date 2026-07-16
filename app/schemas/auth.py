from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.constants import ROLES

Role = Literal[ROLES]  # type: ignore[valid-type]


class LoginRequest(BaseModel):
    email: str
    password: str
    totp_code: str | None = None


class LoginResponse(BaseModel):
    email: str
    role: str


class ActorInfo(BaseModel):
    kind: Literal["user", "token"]
    id: int
    label: str
    role: str


class TokenCreate(BaseModel):
    name: str
    role: Role = "viewer"
    expires_at: datetime | None = None


class TokenRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    role: str
    last_used_at: datetime | None
    expires_at: datetime | None
    created_at: datetime


class TokenCreated(TokenRead):
    token: str
