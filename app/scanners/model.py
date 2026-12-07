from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr


class ScanTool(StrEnum):
    RUFF = "ruff"
    BANDIT = "bandit"


class Severity(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ToolStatus(StrEnum):
    OK = "ok"
    TIMEOUT = "timeout"
    FAILED = "failed"
    OUTPUT_TOO_LARGE = "output_too_large"
    INVALID_OUTPUT = "invalid_output"


class ScanStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"
    SKIPPED = "skipped"


class ScanFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    tool: ScanTool
    rule_id: str = Field(max_length=40)
    severity: Severity
    file_path: str = Field(max_length=500)
    line: int | None = Field(default=None, ge=1)
    title: str
    fingerprint: str = Field(min_length=32, max_length=32)
    details: dict[str, Any] = Field(default_factory=dict)


class ToolRun(BaseModel):
    model_config = ConfigDict(frozen=True)

    tool: ScanTool
    status: ToolStatus
    exit_code: int | None = None
    duration_s: float = Field(default=0.0, ge=0)
    found: int = Field(default=0, ge=0, description="Findings the tool reported that passed validation.")
    dropped: int = Field(default=0, ge=0, description="Entries rejected as malformed or pointing outside the repo.")


class ScanSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: ScanStatus
    reason: str | None = None
    image_id: str | None = None
    files: int = Field(default=0, ge=0, description="Python files scanned.")
    tools: list[ToolRun] = Field(default_factory=list)
    total: int = Field(default=0, ge=0, description="Distinct findings, before the storage cap.")
    stored: int = Field(default=0, ge=0)
    truncated: bool = False
    by_severity: dict[Severity, int] = Field(default_factory=dict)


class ScanReport(ScanSummary):
    findings: list[ScanFinding] = Field(default_factory=list)


class RuffLocation(BaseModel):
    row: StrictInt
    column: StrictInt | None = None


class RuffItem(BaseModel):
    code: StrictStr | None = None
    name: StrictStr | None = None
    message: StrictStr
    filename: StrictStr
    location: RuffLocation | None = None


class BanditCwe(BaseModel):
    id: StrictInt | None = None


class BanditItem(BaseModel):
    test_id: StrictStr
    test_name: StrictStr | None = None
    filename: StrictStr
    line_number: StrictInt
    issue_severity: StrictStr
    issue_confidence: StrictStr | None = None
    issue_text: StrictStr
    issue_cwe: BanditCwe | None = None


class ParsedOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    findings: list[ScanFinding] = Field(default_factory=list)
    dropped: int = Field(default=0, ge=0)
