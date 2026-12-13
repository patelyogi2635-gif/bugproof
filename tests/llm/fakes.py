import asyncio
import json
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.llm.controller import build_llm_runtime
from app.llm.model import CallRecord, ChatMessage, LLMRequest, LLMRuntime, Role

GROQ_HOST = "api.groq.com"
OPENROUTER_HOST = "openrouter.ai"
GROQ_KEY = "gsk_test_groq_key_0001"
OPENROUTER_KEY = "sk-or-test-openrouter-key-0002"
GROQ_MAIN_MODEL = "openai/gpt-oss-120b"
GROQ_SMALL_MODEL = "openai/gpt-oss-20b"
GROQ_MAIN = f"{GROQ_HOST}/{GROQ_MAIN_MODEL}"
GROQ_SMALL = f"{GROQ_HOST}/{GROQ_SMALL_MODEL}"
START_TIME = 1000.0
HANG_S = 30.0

Reply = httpx.Response | Exception | float


class FakeClock(BaseModel):
    now: float = START_TIME
    sleeps: list[float] = Field(default_factory=list)


class FakeLLM(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    runtime: LLMRuntime
    requests: list[httpx.Request]
    records: list[CallRecord]
    clock: FakeClock
    script: dict[str, list[Reply]]


def chat_body(
    content: str | None = "ok",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    usage: bool = True,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an OpenAI-style chat completion body.

    Args:
        content: Answer text.
        prompt_tokens: Reported prompt tokens.
        completion_tokens: Reported completion tokens.
        usage: Whether to include usage.
        tool_calls: Tool calls to include.

    Returns:
        JSON body.
    """
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    body: dict[str, Any] = {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}
    if usage:
        body["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
    return body


def chat_reply(content: str | None = "ok", headers: dict[str, str] | None = None, **kwargs: Any) -> httpx.Response:
    """Build a successful chat completion response.

    Args:
        content: Answer text.
        headers: Response headers.
        **kwargs: Passed to ``chat_body``.

    Returns:
        200 response.
    """
    return httpx.Response(200, json=chat_body(content, **kwargs), headers=headers)


def error_reply(status: int, code: str | int | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
    """Build a provider error response.

    Args:
        status: HTTP status.
        code: ``error.code`` value.
        headers: Response headers.

    Returns:
        Error response.
    """
    error: dict[str, Any] = {"message": "provider said no"}
    if code is not None:
        error["code"] = code
    return httpx.Response(status, json={"error": error}, headers=headers)


def scripted_transport(script: dict[str, list[Reply]], requests: list[httpx.Request]) -> httpx.MockTransport:
    """Answer each provider host, or each ``host/model``, from its own queue of scripted replies.

    Args:
        script: Replies per ``host/model`` key (checked first) or per host, used in order; an exception is raised
            instead of answering, and a number makes the provider hang for that many real seconds.
        requests: Every request received is appended here.

    Returns:
        Mock transport that fails the test on an unscripted call.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        model = json.loads(request.content).get("model") if request.content else None
        queue = script.get(f"{request.url.host}/{model}") or script.get(request.url.host)
        if not queue:
            raise AssertionError(f"unscripted call to {request.url.host} for {model}")
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, float | int):
            await asyncio.sleep(reply)
            raise AssertionError("the hang outlived the call timeout")
        return reply

    return httpx.MockTransport(handler)


def llm_settings(**overrides: Any) -> Settings:
    """Settings with fake keys for both providers and, unless overridden, no small Groq model; OpenRouter serves
    every tier here so fallback tests reach it (production default: small steps only).

    Args:
        **overrides: Setting overrides; pass ``llm_groq_small_model=GROQ_SMALL_MODEL`` for the two-model chain.

    Returns:
        Settings that never read the environment file.
    """
    values: dict[str, Any] = {
        "groq_api_key": GROQ_KEY,
        "openrouter_api_key": OPENROUTER_KEY,
        "llm_groq_small_model": None,
        "llm_openrouter_tiers": ("main", "small"),
        **overrides,
    }
    return Settings(_env_file=None, **values)


def fake_llm(script: dict[str, list[Reply]], settings: Settings | None = None) -> FakeLLM:
    """Build an LLM runtime whose providers answer from a script, with a fake clock.

    Args:
        script: Replies per host (``GROQ_HOST``, ``OPENROUTER_HOST``).
        settings: Settings; ``llm_settings()`` when None.

    Returns:
        The fake, exposing the runtime, received requests, call records and the clock.
    """
    clock = FakeClock()
    requests: list[httpx.Request] = []
    records: list[CallRecord] = []

    async def record(call: CallRecord) -> None:
        records.append(call)

    async def sleep(seconds: float) -> None:
        clock.sleeps.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    runtime = build_llm_runtime(
        settings or llm_settings(),
        transport=scripted_transport(script, requests),
        recorder=record,
        clock=lambda: clock.now,
        sleep=sleep,
    )
    return FakeLLM.model_construct(runtime=runtime, requests=requests, records=records, clock=clock, script=script)


def user_request(text: str = "What does f do?", step: str = "test", **kwargs: Any) -> LLMRequest:
    """Build a small request.

    Args:
        text: User message.
        step: Step name.
        **kwargs: Extra request fields.

    Returns:
        LLM request.
    """
    return LLMRequest(step=step, messages=[ChatMessage(role=Role.USER, content=text)], **kwargs)


def sent_body(request: httpx.Request) -> dict[str, Any]:
    """Decode a request body sent to a provider.

    Args:
        request: Captured request.

    Returns:
        JSON body.
    """
    return json.loads(request.content)


def hosts(requests: list[httpx.Request]) -> list[str]:
    """List the hosts called, in order.

    Args:
        requests: Captured requests.

    Returns:
        Host names.
    """
    return [request.url.host for request in requests]


def statuses(records: list[CallRecord]) -> list[str]:
    """List the recorded call statuses, in order.

    Args:
        records: Call records.

    Returns:
        Status values.
    """
    return [record.status.value for record in records]
