from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.repomap.model import RepoMap


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class FindingStatus(StrEnum):
    UNVERIFIED = "unverified"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    FIXED = "fixed"


class EventType(StrEnum):
    RUN_CREATED = "run_created"
    STATUS_CHANGED = "status_changed"
    STEP_STARTED = "step_started"
    STEP_FINISHED = "step_finished"
    RETRY_SCHEDULED = "retry_scheduled"
    LEASE_EXPIRED = "lease_expired"
    MAP_READY = "map_ready"


ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.RUNNING: frozenset({RunStatus.QUEUED, RunStatus.DONE, RunStatus.FAILED}),
    RunStatus.DONE: frozenset(),
    RunStatus.FAILED: frozenset(),
}
TERMINAL_STATUSES: frozenset[RunStatus] = frozenset({RunStatus.DONE, RunStatus.FAILED})
REUSABLE_STATUSES: frozenset[RunStatus] = frozenset({RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.DONE})


class RunRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    repo_full_name: str
    repo_url: str
    ref: str
    commit_sha: str
    status: RunStatus
    error_code: str | None = None
    error_message: str | None = None
    event_seq: int = Field(ge=0)
    attempts: int = Field(default=0, ge=0)
    next_attempt_at: datetime | None = None
    lease_token: UUID | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    map_schema_version: int | None = None
    map_config_hash: str | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RunCreate(BaseModel):
    repo_url: str = Field(min_length=19, max_length=300, examples=["https://github.com/pallets/itsdangerous"])
    ref: str | None = Field(
        default=None, max_length=200, description="Branch, tag or commit SHA. Defaults to the default branch."
    )


class RunOut(BaseModel):
    id: UUID
    repo_full_name: str
    repo_url: str
    ref: str
    commit_sha: str
    status: RunStatus
    error_code: str | None = None
    error_message: str | None = None
    attempts: int = 0
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RunPage(BaseModel):
    items: list[RunOut]
    next_cursor: str | None = Field(
        default=None, description="Pass as `cursor` to get the next page; null on the last page."
    )


class RunEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: UUID
    seq: int = Field(ge=1)
    type: EventType
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RunMapOut(BaseModel):
    run_id: UUID
    commit_sha: str
    schema_version: int
    budget: int = Field(ge=0)
    estimated_tokens: int = Field(ge=0)
    rendered: str = Field(description="Token-budgeted text map, as the agents will see it.")
    map: RepoMap
