from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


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


ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.RUNNING: frozenset({RunStatus.DONE, RunStatus.FAILED}),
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
