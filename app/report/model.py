from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.agent.model import AgentSummary, CitedEvidence, FixReason, FixStatus, PredictedActual, SuiteCheck
from app.runs.model import FindingSource, FindingStatus
from app.sandbox.model import BaselineStatus
from app.scanners.model import ScanSummary, Severity


class ReportFormat(StrEnum):
    JSON = "json"
    MARKDOWN = "markdown"


class ReportRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int
    source: FindingSource
    status: FindingStatus
    tool: str | None = None
    rule_id: str | None = None
    severity: Severity
    file_path: str
    line: int | None = None
    title: str
    hypothesis: dict[str, Any] | None = None
    selected: bool | None = None
    rank: int | None = None
    verdict_reason: str | None = None
    failure: dict[str, Any] | None = None
    cited_evidence: list[dict[str, Any]] | None = None
    repro_test: str | None = None
    verify_output: str | None = None
    verify_attempts: int = 0
    fix: dict[str, Any] | None = None


class ReportFix(BaseModel):
    status: FixStatus
    reason: FixReason | None = None
    attempts: int = 0
    diff: str | None = None
    rationale: str | None = None
    suite: SuiteCheck | None = Field(default=None, description="Full suite with the patch, compared to the baseline.")
    warnings: list[str] = Field(default_factory=list, description="Review hints, e.g. a patch that may special-case.")
    output: str | None = Field(default=None, description="What went wrong with the last failed attempt.")


class ReportBug(BaseModel):
    seq: int
    file: str
    line: int | None = None
    function: str
    severity: Severity
    claim: str
    expected: str
    predicted_actual: PredictedActual
    observed: str | None = Field(default=None, description="The actual value or exception the failing test showed.")
    evidence: list[CitedEvidence] = Field(description="Why the expected behavior is right, with the repo's own text.")
    repro_test: str = Field(description="The generated test that fails on the original code.")
    failure_output: str | None = Field(default=None, description="How the test failed on the original code (capped).")
    verify_attempts: int = 0
    fix: ReportFix | None = Field(default=None, description="The fixer's outcome; null when no fix was attempted.")


class ReportRejected(BaseModel):
    seq: int
    file: str
    line: int | None = None
    function: str | None = None
    claim: str
    reason: str | None = Field(default=None, description="Why the verifier rejected it, e.g. `unexpected_failure`.")


class ReportSuggestion(BaseModel):
    seq: int
    source: FindingSource
    tool: str | None = None
    rule_id: str | None = None
    severity: Severity
    file: str
    line: int | None = None
    title: str
    note: str = Field(description="Why it is unverified.")


class ReportCounts(BaseModel):
    fixed: int = Field(ge=0, description="Confirmed by a failing test and fixed without regressions.")
    confirmed_not_fixed: int = Field(ge=0, description="Confirmed by a failing test, no accepted fix.")
    rejected: int = Field(ge=0)
    unverified: int = Field(ge=0, description="Agent hypotheses not verified plus static scan leads.")
    flagged_fixes: int = Field(ge=0, description="Fixes with review warnings.")


class ReportBaseline(BaseModel):
    status: BaselineStatus
    python: str | None = None
    total: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0


class RunReport(BaseModel):
    run_id: UUID
    repo_full_name: str
    repo_url: str
    commit_sha: str
    finished_at: datetime | None = None
    bugproof_version: str
    counts: ReportCounts
    baseline: ReportBaseline | None = None
    agent: AgentSummary | None = None
    scan: ScanSummary | None = None
    fixed: list[ReportBug] = Field(description="Confirmed bugs with an accepted fix, most severe first.")
    confirmed: list[ReportBug] = Field(description="Confirmed bugs without an accepted fix, most severe first.")
    rejected: list[ReportRejected] = Field(description="Hypotheses the verifier disproved.")
    unverified: list[ReportSuggestion] = Field(description="Unproven agent hypotheses, then static scan leads.")
