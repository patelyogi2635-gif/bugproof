import json
import logging

import httpx
import pytest

from app.core.errors import AppError, ErrorCode
from app.llm.controller import build_request_body, complete, new_run_budget, provider_configs
from app.llm.model import ChatMessage, ModelTier, Role, ToolCall, ToolFunction, ToolMode
from tests.llm.fakes import (
    GROQ_HOST,
    GROQ_KEY,
    OPENROUTER_HOST,
    chat_reply,
    error_reply,
    fake_llm,
    hosts,
    llm_settings,
    sent_body,
    statuses,
    user_request,
)

READ_CALL = ToolCall(id="c1", function=ToolFunction(name="read_file", arguments='{"path": "pkg/mod.py"}'))
TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object", "properties": {}}}}]


def output_failure(code: str, generation: str | None = None) -> httpx.Response:
    error: dict = {"message": "model output failed", "type": "invalid_request_error", "code": code}
    if generation is not None:
        error["failed_generation"] = generation
    return httpx.Response(400, json={"error": error})


def budget():
    return new_run_budget(llm_settings())


def failed_generation_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == "llm_failed_generation"]


async def test_openrouter_serves_only_small_steps_by_default() -> None:
    settings = llm_settings(llm_openrouter_tiers=("small",), llm_max_retries=0)
    fake = fake_llm({GROQ_HOST: [error_reply(503), error_reply(503)], OPENROUTER_HOST: [chat_reply("small")]}, settings)

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), budget())
    result = await complete(fake.runtime, user_request(tier=ModelTier.SMALL), budget())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert hosts(fake.requests) == [GROQ_HOST, GROQ_HOST, OPENROUTER_HOST]
    assert result.content == "small"


def test_default_settings_keep_openrouter_out_of_main_steps() -> None:
    configs = {config.name.value: config for config in provider_configs(llm_settings(llm_openrouter_tiers=("small",)))}

    assert configs["groq"].tiers == frozenset(ModelTier) and configs["groq"].native_tools
    assert configs["openrouter"].tiers == frozenset({ModelTier.SMALL}) and not configs["openrouter"].native_tools


async def test_native_requests_without_a_native_model_fail_before_any_call() -> None:
    fake = fake_llm({}, llm_settings(llm_groq_native_tools=False))

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE), budget())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert caught.value.details == {"reason": "no_provider_for_step", "tier": "main", "tool_mode": "native"}
    assert fake.requests == []


async def test_json_actions_requests_skip_native_models() -> None:
    fake = fake_llm({OPENROUTER_HOST: [chat_reply("from openrouter")]})

    result = await complete(fake.runtime, user_request(tool_mode=ToolMode.JSON_ACTIONS), budget())

    assert result.content == "from openrouter"
    assert hosts(fake.requests) == [OPENROUTER_HOST]


async def test_native_requests_skip_models_without_native_tools() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(503), error_reply(503), error_reply(503)]})

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE), budget())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert set(hosts(fake.requests)) == {GROQ_HOST}


def test_tool_messages_are_sent_in_openai_shape() -> None:
    config = provider_configs(llm_settings())[0]
    request = user_request(
        tools=TOOLS,
        tool_choice="required",
        tool_mode=ToolMode.NATIVE,
    ).model_copy(
        update={
            "messages": [
                ChatMessage(role=Role.USER, content="find bugs"),
                ChatMessage(role=Role.ASSISTANT, tool_calls=[READ_CALL]),
                ChatMessage(role=Role.TOOL, tool_call_id="c1", content="file text"),
            ]
        }
    )

    body = build_request_body(config, request, 100)

    assert body["tools"] == TOOLS
    assert body["tool_choice"] == "required"
    assert "response_format" not in body
    assert body["messages"] == [
        {"role": "user", "content": "find bugs"},
        {"role": "assistant", "content": None, "tool_calls": [READ_CALL.model_dump(mode="json")]},
        {"role": "tool", "content": "file text", "tool_call_id": "c1"},
    ]


async def test_a_secret_in_tool_call_arguments_is_never_sent() -> None:
    fake = fake_llm({})
    leaked = ToolCall(id="c1", function=ToolFunction(name="read_file", arguments=json.dumps({"path": GROQ_KEY})))
    request = user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE).model_copy(
        update={
            "messages": [
                ChatMessage(role=Role.USER, content="x"),
                ChatMessage(role=Role.ASSISTANT, tool_calls=[leaked]),
            ]
        }
    )

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, request, budget())

    assert caught.value.code == ErrorCode.INTERNAL_ERROR
    assert fake.requests == []


async def test_tool_use_failed_logs_the_capped_redacted_generation_and_falls_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="app.llm.controller")
    settings = llm_settings(llm_failed_generation_log_chars=60, llm_openrouter_native_tools=True)
    generation = f"read_file {GROQ_KEY}\n" + "x" * 500
    fake = fake_llm(
        {GROQ_HOST: [output_failure("tool_use_failed", generation)], OPENROUTER_HOST: [chat_reply("ok")]}, settings
    )

    result = await complete(fake.runtime, user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE), budget())

    assert result.content == "ok"
    assert statuses(fake.records) == ["bad_request", "ok"]
    assert fake.records[0].error_code == "tool_use_failed"
    assert fake.runtime.providers[0].breaker.failures == 0
    logged = failed_generation_logs(caplog)
    assert len(logged) == 1
    assert logged[0].failed_generation.startswith("read_file [redacted] xxx")
    assert len(logged[0].failed_generation) == 60
    assert (logged[0].provider, logged[0].step, logged[0].error_code) == ("groq", "test", "tool_use_failed")
    assert GROQ_KEY not in caplog.text
    assert all("failed_generation" not in record.model_dump() for record in fake.records)


async def test_failed_generation_logging_can_be_turned_off(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="app.llm.controller")
    settings = llm_settings(llm_failed_generation_log_chars=0, llm_provider_order=("groq",))
    fake = fake_llm({GROQ_HOST: [output_failure("tool_use_failed", "secret code")]}, settings)

    with pytest.raises(AppError):
        await complete(fake.runtime, user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE), budget())

    logged = failed_generation_logs(caplog)
    assert len(logged) == 1 and logged[0].failed_generation is None
    assert "secret code" not in caplog.text


async def test_output_failures_everywhere_are_invalid_output_not_an_outage() -> None:
    settings = llm_settings(llm_openrouter_native_tools=True)
    fake = fake_llm(
        {
            GROQ_HOST: [output_failure("tool_use_failed", "a")],
            OPENROUTER_HOST: [output_failure("json_validate_failed")],
        },
        settings,
    )

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE), budget())

    assert caught.value.code == ErrorCode.LLM_INVALID_OUTPUT
    assert [provider["error_code"] for provider in caught.value.details["providers"]] == [
        "tool_use_failed",
        "json_validate_failed",
    ]
    assert len(fake.requests) == 2
    assert [state.breaker.failures for state in fake.runtime.providers] == [0, 0]


async def test_an_output_failure_next_to_an_outage_is_still_unavailable() -> None:
    settings = llm_settings(llm_openrouter_native_tools=True, llm_max_retries=0)
    fake = fake_llm({GROQ_HOST: [output_failure("tool_use_failed")], OPENROUTER_HOST: [error_reply(503)]}, settings)

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(tools=TOOLS, tool_mode=ToolMode.NATIVE), budget())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE


async def test_tool_choice_is_sent_only_with_tools() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply("a"), chat_reply("b")]})

    await complete(fake.runtime, user_request(tools=TOOLS, tool_choice="required", tool_mode=ToolMode.NATIVE), budget())
    await complete(fake.runtime, user_request(tool_choice="required"), budget())

    assert sent_body(fake.requests[0])["tool_choice"] == "required"
    assert "tool_choice" not in sent_body(fake.requests[1])
