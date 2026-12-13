import asyncio
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.config import Settings

STEP_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"


class ProviderName(StrEnum):
    GROQ = "groq"
    OPENROUTER = "openrouter"


class ModelTier(StrEnum):
    MAIN = "main"
    SMALL = "small"


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ToolMode(StrEnum):
    ANY = "any"
    NATIVE = "native"
    JSON_ACTIONS = "json_actions"


class CallStatus(StrEnum):
    OK = "ok"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    UPSTREAM_ERROR = "upstream_error"
    BAD_REQUEST = "bad_request"
    AUTH_FAILED = "auth_failed"
    INVALID_OUTPUT = "invalid_output"
    BUDGET_EXCEEDED = "budget_exceeded"


class ProviderConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: ProviderName
    base_url: str
    model: str
    tier: ModelTier = ModelTier.MAIN
    api_key: SecretStr
    rpm: int
    tpm: int
    json_schema: bool
    reasoning_effort: str | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    native_tools: bool = False
    tiers: frozenset[ModelTier] = frozenset(ModelTier)


class ToolFunction(BaseModel):
    name: str = Field(max_length=200)
    arguments: str = ""


class ToolCall(BaseModel):
    id: str = Field(max_length=200)
    type: str = "function"
    function: ToolFunction


class ChatMessage(BaseModel):
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = Field(default=None, max_length=200)


class LLMRequest(BaseModel):
    step: str = Field(pattern=STEP_PATTERN)
    tier: ModelTier = ModelTier.MAIN
    messages: list[ChatMessage] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float = Field(default=0.0, ge=0, le=2)
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    tool_mode: ToolMode = ToolMode.ANY
    response_schema: dict[str, Any] | None = None
    response_schema_name: str = Field(default="response", pattern=r"^[A-Za-z0-9_-]{1,64}$")


class Usage(BaseModel):
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        """Tokens the provider billed for the call.

        Returns:
            Prompt plus completion tokens.
        """
        return self.prompt_tokens + self.completion_tokens


class LLMResult(BaseModel):
    content: str | None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    finish_reason: str | None = None
    provider: ProviderName
    model: str
    usage: Usage
    latency_ms: int
    attempts: int


class CallRecord(BaseModel):
    run_id: UUID | None
    step: str
    provider: ProviderName | None
    model: str | None
    attempt: int = Field(ge=0)
    status: CallStatus
    error_code: str | None = None
    http_status: int | None = None
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    estimated_tokens: int = Field(ge=0)
    charged_tokens: int = Field(ge=0)
    latency_ms: int = Field(ge=0)


class LimiterState(BaseModel):
    rpm: int
    tpm: int
    requests: float
    tokens: float
    updated_at: float


class BreakerState(BaseModel):
    failures: int = 0
    open_until: float = 0.0
    probing: bool = False


class ProviderState(BaseModel):
    config: ProviderConfig
    limiter: LimiterState
    breaker: BreakerState = Field(default_factory=BreakerState)
    paused_until: float = 0.0
    json_schema_refused: set[str] = Field(default_factory=set)


class RunBudget(BaseModel):
    run_id: UUID | None
    limit: int = Field(ge=0)
    used: int = Field(default=0, ge=0)
    reserved: int = Field(default=0, ge=0)


class AttemptOutcome(BaseModel):
    status: CallStatus
    http_status: int | None = None
    error_code: str | None = None
    retry_after_s: float | None = None
    result: LLMResult | None = None
    usage_reported: bool = False
    remaining_tokens: int | None = None
    latency_ms: int = 0
    error_message: str | None = None
    failed_generation: str | None = Field(default=None, repr=False)


class ProviderFailure(BaseModel):
    provider: ProviderName
    model: str | None = None
    status: str
    error_code: str | None = None
    attempts: int = 0
    message: str | None = None


class WireMessage(BaseModel):
    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class WireChoice(BaseModel):
    message: WireMessage
    finish_reason: str | None = None


class WireUsage(BaseModel):
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)


class WireCompletion(BaseModel):
    choices: list[WireChoice] = Field(min_length=1)
    usage: WireUsage | None = None


Recorder = Callable[[CallRecord], Awaitable[None]]
Clock = Callable[[], float]
Sleeper = Callable[[float], Awaitable[None]]


async def discard_record(record: CallRecord) -> None:
    """Recorder that keeps nothing, for the dev CLI and tests that do not check records.

    Args:
        record: Call record.
    """
    return


class LLMRuntime(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    settings: Settings
    http: httpx.AsyncClient
    providers: list[ProviderState]
    secrets: list[str] = Field(default_factory=list, repr=False)
    recorder: Recorder = discard_record
    clock: Clock
    sleep: Sleeper = asyncio.sleep
    show_provider_errors: bool = False


class ProbeResult(BaseModel):
    model: str
    status: CallStatus
    http_status: int | None = None
    error_code: str | None = None
    message: str | None = None
    latency_ms: int = 0
    json_mode: str = "json_schema"


class DemoAnswer(BaseModel):
    answer: str = Field(description="Short answer to the question.")
    confidence: float = Field(ge=0, le=1, description="How sure the answer is, from 0 to 1.")
