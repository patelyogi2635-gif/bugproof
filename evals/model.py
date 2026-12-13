from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.agent.model import CodeEdit
from app.runs.model import FindingStatus


class BugOrigin(StrEnum):
    HAND = "hand"
    MUTATION = "mutation"


class Label(StrEnum):
    FALSE_CONFIRM = "false_confirm"
    REAL_UNSEEDED_BUG = "real_unseeded_bug"


class RepStatus(StrEnum):
    DONE = "done"
    FAILED = "failed"
    TIMEOUT = "timeout"


class TruthBug(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=100)
    file: str = Field(min_length=1)
    function: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    origin: BugOrigin
    description: str = Field(min_length=1)
    holdout: str = Field(pattern=r"^test_holdout_[a-z0-9_]+\.py$")
    fix: list[CodeEdit] = Field(min_length=1)


class RepoTruth(BaseModel):
    bugs: list[TruthBug] = Field(default_factory=list)


class BenchRepo(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(pattern=r"^[a-z0-9_]+$")
    root: Path
    truth: RepoTruth

    @property
    def repo_dir(self) -> Path:
        """Folder copied into the pipeline; truth and holdout tests stay outside it."""
        return self.root / "repo"

    @property
    def holdout_dir(self) -> Path:
        """Folder of the hidden holdout tests."""
        return self.root / "holdout"


class EvalFinding(BaseModel):
    seq: int
    file: str
    line: int
    function: str = Field(description="Function at the finding's line from the repo map, else the stated name.")
    stated_function: str
    claim: str
    status: FindingStatus
    fix_warnings: int = 0
    matched_bug: str | None = None
    repro_test: str | None = Field(default=None, exclude=True)
    repro_path: str | None = None

    @property
    def is_confirmed(self) -> bool:
        """Whether a failing test proved it (confirmed, with or without an accepted fix)."""
        return self.status in (FindingStatus.CONFIRMED, FindingStatus.FIXED)


class RepoRun(BaseModel):
    repo: str
    repetition: int = Field(ge=1)
    run_id: str
    status: RepStatus
    error_code: str | None = None
    seeded: int = Field(ge=0)
    findings: list[EvalFinding] = Field(default_factory=list)
    holdout: dict[str, bool] = Field(default_factory=dict, description="Truth bug id to holdout passed.")
    holdout_problem: str | None = None
    regressions: list[str] = Field(default_factory=list, description="Own tests failing after the accepted fixes.")
    llm_calls: int = 0
    tokens: int = 0
    models: list[str] = Field(default_factory=list)
    wall_s: float = 0.0


class RepoMetrics(BaseModel):
    repo: str
    repetition: int
    status: RepStatus
    seeded: int
    found: int
    hypotheses: int
    hypotheses_matching: int
    rejected: int
    confirmed: int
    confirmed_matching: int
    unmatched_confirmed: int
    false_confirms: int = Field(description="Confirmed findings on a repo without seeded bugs (raw, before labels).")
    labeled_correct: int
    fixed: int
    holdout_passed: int
    holdout_total: int
    regressions: int
    llm_calls: int
    tokens: int
    wall_s: float
    recall: float | None
    precision: float | None
    precision_labeled: float | None
    llm_precision: float | None
    fix_rate: float | None


class Spread(BaseModel):
    mean: float | None
    min: float | None
    max: float | None


class UnmatchedFinding(BaseModel):
    key: str = Field(description="repo:file:function, the key used in labels.json.")
    repo: str
    repetition: int
    seq: int
    file: str
    function: str
    claim: str
    repro_path: str | None
    label: Label | None


class EvalMetadata(BaseModel):
    bugproof_version: str
    git_sha: str
    date: str
    repetitions: int
    configured_models: list[str]
    used_models: list[str]


class EvalReport(BaseModel):
    metadata: EvalMetadata
    repos: list[RepoMetrics]
    totals: list[RepoMetrics] = Field(description="One pooled row per repetition, repo '(all)'.")
    spread: dict[str, Spread] = Field(description="Mean and min-max over repetitions of the pooled metrics.")
    unmatched: list[UnmatchedFinding]
    labels_applied: int
