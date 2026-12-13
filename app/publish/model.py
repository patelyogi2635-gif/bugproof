from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.runs.model import RunStatus


class PublicationStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class PublicationRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: UUID
    status: PublicationStatus
    repo_full_name: str
    branch: str
    attempts: int = Field(default=0, ge=0)
    next_attempt_at: datetime | None = None
    lease_token: UUID | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    base_branch: str | None = None
    commit_sha: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None


class PublicationOut(BaseModel):
    run_id: UUID
    run_status: RunStatus = Field(description="The run's status after this request.")
    status: PublicationStatus = Field(description="Publish job status: queued, running, done or failed.")
    repo_full_name: str
    branch: str = Field(description="Always `bugproof/<run-id>`; never the default branch.")
    base_branch: str | None = Field(default=None, description="The default branch the draft PR targets.")
    commit_sha: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    attempts: int = 0
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(description="First approval; also the commit's author and committer date.")
    updated_at: datetime
    finished_at: datetime | None = None


class RejectBody(BaseModel):
    reason: str | None = Field(default=None, max_length=5000, description="Why the fixes are not published.")


class FixToPublish(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int = Field(ge=1)
    file: str
    function: str
    claim: str
    edits: list[dict[str, str]] = Field(min_length=1)
    diff: str
    repro_test: str = Field(min_length=1)


class TreeEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    mode: str
    type: str
    sha: str
    size: int | None = None


class BaseTree(BaseModel):
    model_config = ConfigDict(frozen=True)

    sha: str
    entries: dict[str, TreeEntry]


class RepoAccess(BaseModel):
    model_config = ConfigDict(frozen=True)

    full_name: str
    default_branch: str
    can_push: bool
    archived: bool


class CommitIdentity(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    email: str


class PlannedFile(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    mode: str
    content: bytes


class PublishPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    files: list[PlannedFile] = Field(min_length=1)
    commit_message: str
    pr_title: str
    pr_body: str


class PullRequestRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    number: int = Field(ge=1)
    url: str
    draft: bool | None = None
    state: str | None = None


class PublishResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    base_branch: str
    commit_sha: str
    pr_number: int
    pr_url: str
    reused_ref: bool = False
    reused_pr: bool = False


class WritePacer(BaseModel):
    last_write_at: float | None = None
