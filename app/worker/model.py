from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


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


class PipelineResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    map_schema_version: int = Field(ge=1)
    map_config_hash: str = Field(min_length=1)
    map_cached: bool = False


class JobOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: OutcomeKind
    delay_s: float = Field(default=0.0, ge=0)
    error_code: str | None = None
    error_message: str | None = None
