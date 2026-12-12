from datetime import datetime
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.agent.model import AgentSummary
from app.sandbox.model import SandboxReport
from app.scanners.model import ScanReport


class OutcomeKind(StrEnum):
    COMPLETE = "complete"
    RETRY = "retry"
    FAIL = "fail"


class LeaseEnd(StrEnum):
    LOST = "lost"
    SELF_FENCED = "self_fenced"


class PipelineStep(StrEnum):
    CLONE = "clone"
    MAP = "map"
    BASELINE = "baseline"
    SCAN = "scan"


class PipelineResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    map_schema_version: int = Field(ge=1)
    map_config_hash: str = Field(min_length=1)
    map_cached: bool = False
    baseline: SandboxReport | None = None
    scan: ScanReport | None = None
    agent: AgentSummary | None = None


class JobOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: OutcomeKind
    delay_s: float = Field(default=0.0, ge=0)
    error_code: str | None = None
    error_message: str | None = None


class AttemptFolder(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    path: Path
    modified_at: datetime


class RunFolder(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: UUID
    path: Path
    modified_at: datetime
    attempts: list[AttemptFolder] = Field(default_factory=list)
