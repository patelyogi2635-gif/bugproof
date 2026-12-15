from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class UserRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    github_id: int
    login: str
    created_at: datetime
    last_login_at: datetime


class SessionUser(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_hash: str
    csrf_token: str
    last_seen_at: datetime
    user_id: UUID
    github_id: int
    login: str


class CurrentUser(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    github_id: int
    login: str
    is_admin: bool = False
    csrf_token: str = Field(repr=False)


class GitHubIdentity(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int = Field(ge=1)
    login: str = Field(min_length=1, max_length=39)


class LoginStart(BaseModel):
    model_config = ConfigDict(frozen=True)

    authorize_url: str
    state: str = Field(repr=False)


class LoginResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str = Field(repr=False)
    user: UserRecord


class MeOut(BaseModel):
    login: str
    github_id: int
    is_admin: bool
    csrf_token: str = Field(description="Send it back as `X-CSRF-Token` on every POST.")
    publish_enabled: bool


class QuotaOut(BaseModel):
    used_today: int = Field(ge=0)
    per_day: int | None = Field(description="Runs a user may start per UTC day; null means no limit.")
    remaining: int | None = Field(description="Runs left today; null means no limit.")
    resets_at: datetime
