from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.repomap.model import RepoMap
from app.sandbox.model import BaselineStatus, TestCaseResult
from app.scanners.model import ScanSummary, ScanTool, Severity


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    PUBLISH_FAILED = "publish_failed"
    REJECTED = "rejected"


class FindingStatus(StrEnum):
    UNVERIFIED = "unverified"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    FIXED = "fixed"


class FindingSource(StrEnum):
    SCANNER = "scanner"
    AGENT = "agent"


class EventType(StrEnum):
    RUN_CREATED = "run_created"
    STATUS_CHANGED = "status_changed"
    STEP_STARTED = "step_started"
    STEP_FINISHED = "step_finished"
    RETRY_SCHEDULED = "retry_scheduled"
    LEASE_EXPIRED = "lease_expired"
    MAP_READY = "map_ready"
    BASELINE_READY = "baseline_ready"
    SCAN_READY = "scan_ready"
    HYPOTHESES_READY = "hypotheses_ready"
    FINDING_VERIFIED = "finding_verified"
    FINDING_FIXED = "finding_fixed"
    AGENT_FINISHED = "agent_finished"
    PUBLISH_STARTED = "publish_started"
    PUBLISHED = "published"
    PUBLISH_FAILED = "publish_failed"


ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.RUNNING: frozenset({RunStatus.QUEUED, RunStatus.DONE, RunStatus.FAILED, RunStatus.AWAITING_APPROVAL}),
    RunStatus.DONE: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.AWAITING_APPROVAL: frozenset({RunStatus.PUBLISHING, RunStatus.REJECTED}),
    RunStatus.PUBLISHING: frozenset({RunStatus.PUBLISHED, RunStatus.PUBLISH_FAILED}),
    RunStatus.PUBLISHED: frozenset(),
    RunStatus.PUBLISH_FAILED: frozenset({RunStatus.PUBLISHING, RunStatus.REJECTED}),
    RunStatus.REJECTED: frozenset(),
}
TERMINAL_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.DONE, RunStatus.FAILED, RunStatus.PUBLISHED, RunStatus.REJECTED}
)
SETTLED_STATUSES: frozenset[RunStatus] = TERMINAL_STATUSES | {RunStatus.AWAITING_APPROVAL, RunStatus.PUBLISH_FAILED}
REUSABLE_STATUSES: frozenset[RunStatus] = frozenset(RunStatus) - {RunStatus.FAILED}
REPORT_STATUSES: frozenset[RunStatus] = SETTLED_STATUSES - {RunStatus.FAILED} | {RunStatus.PUBLISHING}
APPROVABLE_STATUSES: frozenset[RunStatus] = frozenset({RunStatus.AWAITING_APPROVAL, RunStatus.PUBLISH_FAILED})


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
    scan_summary: dict[str, Any] | None = None
    agent_summary: dict[str, Any] | None = None
    owner_id: UUID | None = None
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
    agent_summary: dict[str, Any] | None = Field(
        default=None,
        description="Agent progress: phase, counts of confirmed, rejected and unverified bugs, why it stopped.",
    )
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


class BaselineOut(BaseModel):
    run_id: UUID
    commit_sha: str
    status: BaselineStatus = Field(description="Repository outcome of installing and running its own tests.")
    reason: str | None = Field(default=None, description="Why the baseline stopped early, when it did.")
    python: str | None = None
    image_id: str
    install_sources: list[str]
    install_exit_code: int | None = None
    install_duration_s: float
    install_output: str = Field(description="Start and end of the install output (capped).")
    test_exit_code: int | None = None
    test_duration_s: float
    test_output: str = Field(description="Start and end of the pytest output (capped).")
    output_bytes: int = Field(description="Total pytest output size, including what was cut.")
    output_truncated: bool
    total: int
    passed: int
    failed: int
    errors: int
    skipped: int
    tests: list[TestCaseResult] = Field(description="Stored test cases, filtered by `outcome` when given.")
    tests_truncated: bool = Field(description="True when more test cases ran than were stored.")
    created_at: datetime
    updated_at: datetime


class FindingOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: UUID
    seq: int = Field(ge=1, description="Position in the run's list; scanner findings are ordered most severe first.")
    source: FindingSource
    status: FindingStatus
    tool: ScanTool | None = None
    rule_id: str | None = None
    severity: Severity
    file_path: str
    line: int | None = None
    title: str = Field(
        description="Scanner message, or the agent's claim. Only status `confirmed` means a failing test proved it."
    )
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class FindingEvidenceOut(BaseModel):
    hypothesis: dict[str, Any] = Field(description="The agent's hypothesis, including its cited evidence.")
    rank: int | None = None
    selected: bool = Field(description="Whether the hypothesis was picked for verification.")
    verdict_reason: str | None = Field(default=None, description="Why it was rejected, when it was.")
    failure: dict[str, Any] | None = Field(default=None, description="How the repro test failed (kind, actual value).")
    cited_evidence: list[dict[str, Any]] | None = Field(
        default=None, description="Evidence with the repository's own text at each cited file:line."
    )
    repro_test: str | None = Field(default=None, description="The generated pytest file.")
    verify_output: str | None = Field(default=None, description="The repro test's failure output (capped).")
    verify_attempts: int = 0


class FindingFixOut(BaseModel):
    status: str = Field(description="`fixed` when a patch passed the repro and the full suite, else `failed`.")
    reason: str | None = Field(default=None, description="Why the last attempt failed, when it did.")
    attempts: int = 0
    edits: list[dict[str, Any]] = Field(default_factory=list, description="Accepted search/replace edits, in order.")
    diff: str | None = Field(default=None, description="Unified diff of the accepted patch.")
    rationale: str | None = None
    suite: dict[str, Any] | None = Field(
        default=None, description="Full suite after the patch, compared to the baseline."
    )
    warnings: list[str] = Field(default_factory=list, description="Review hints, e.g. a patch that may special-case.")
    output: str | None = Field(default=None, description="Failure output of the last failed attempt (capped).")


class FindingDetail(FindingOut):
    evidence: FindingEvidenceOut | None = Field(default=None, description="Verification record; null for scan leads.")
    fix: FindingFixOut | None = Field(default=None, description="Fixer record; null when no fix was attempted.")


class FindingPage(BaseModel):
    run_id: UUID
    commit_sha: str
    scan: ScanSummary = Field(description="Scan status per tool and counts over every distinct finding.")
    agent_summary: dict[str, Any] | None = Field(default=None, description="Agent progress, as on the run.")
    items: list[FindingOut]
    next_cursor: str | None = Field(
        default=None, description="Pass as `cursor` to get the next page; null on the last page."
    )
