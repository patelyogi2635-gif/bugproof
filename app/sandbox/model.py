import asyncio
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class BaselineStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NO_TESTS = "no_tests"
    COLLECTION_ERROR = "collection_error"
    TIMEOUT = "timeout"
    OOM = "oom"
    INSTALL_FAILED = "install_failed"
    INSTALL_TIMEOUT = "install_timeout"
    REPORT_MISSING = "report_missing"
    REPORT_INVALID = "report_invalid"
    REPORT_TOO_LARGE = "report_too_large"
    PYTEST_ERROR = "pytest_error"
    UNSUPPORTED_PYTHON = "unsupported_python"
    REPO_TOO_LARGE = "repo_too_large"


class TestOutcome(StrEnum):
    __test__ = False

    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


class ReportState(StrEnum):
    OK = "ok"
    MISSING = "missing"
    INVALID = "invalid"
    TOO_LARGE = "too_large"


class TestCaseResult(BaseModel):
    __test__ = False
    model_config = ConfigDict(frozen=True)

    nodeid: str = Field(max_length=500)
    outcome: TestOutcome
    duration_ms: int = Field(default=0, ge=0)
    message: str | None = None
    details: str | None = None


class JunitReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: ReportState
    tests: list[TestCaseResult] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)

    @property
    def truncated(self) -> bool:
        """Tell whether more test cases were reported than kept."""
        return self.total > len(self.tests)


class InstallPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    python: str
    venv_argv: list[str]
    install_argv: list[str] | None = None
    sources: list[str] = Field(default_factory=list)

    @property
    def needs_network(self) -> bool:
        """Tell whether the plan downloads anything."""
        return self.install_argv is not None


class SandboxInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    image_id: str
    pythons: tuple[str, ...]


class ContainerInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    run_id: str | None = None
    created_epoch: int | None = None
    attempt: str | None = None


class SandboxReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: BaselineStatus
    reason: str | None = None
    python: str | None = None
    image_id: str
    container: str
    install_sources: list[str] = Field(default_factory=list)
    install_exit_code: int | None = None
    install_duration_s: float = Field(default=0.0, ge=0)
    install_output: str = ""
    test_exit_code: int | None = None
    test_duration_s: float = Field(default=0.0, ge=0)
    test_output: str = ""
    output_bytes: int = Field(default=0, ge=0)
    output_truncated: bool = False
    total: int = Field(default=0, ge=0)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    tests: list[TestCaseResult] = Field(default_factory=list)
    tests_truncated: bool = False


class StoredBaseline(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: UUID
    commit_sha: str
    report: SandboxReport
    created_at: datetime
    updated_at: datetime


class SandboxSession(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    report: SandboxReport
    image_id: str
    labels: dict[str, str] = Field(default_factory=dict)
    plan: InstallPlan | None = None
    tar_path: Path | None = None
    work_dir: Path | None = None
    installed_at: str | None = None
    live: bool = False
    tainted: bool = False
    rebuilds: int = Field(default=0, ge=0)
    execs: int = Field(default=0, ge=0)
    unusable_reason: str | None = None
    lock: asyncio.Lock = Field(default_factory=asyncio.Lock, exclude=True, repr=False)


class SessionExec(BaseModel):
    model_config = ConfigDict(frozen=True)

    exit_code: int | None = None
    timed_out: bool = False
    duration_s: float = Field(default=0.0, ge=0)
    output: str = ""
    output_truncated: bool = False
    junit: JunitReport
    tampered: bool = False
    tamper_reason: str | None = None
