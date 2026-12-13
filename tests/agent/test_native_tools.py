import json
import logging
from typing import Any

import httpx
import pytest

from app.agent.controller import hunt_node, inline_schema, resume_state, run_agent_phase
from app.agent.model import AgentState, HunterAnswer
from app.agent.prompts import INSPECT_FIRST, INVALID_TOOL_CALL, TOOL_CALL_REQUIRED
from app.runs.model import FindingStatus
from tests.agent.fakes import (
    CHUNK_FAILURE,
    CHUNK_HYPOTHESIS,
    CHUNK_REPRO,
    MemoryStore,
    agent_settings,
    build_context,
    hunt_answer,
    scripted_runner,
)
from tests.llm.fakes import GROQ_HOST, GROQ_KEY, OPENROUTER_HOST, chat_reply, error_reply, sent_body

SUBMIT = "submit_hypotheses"
FORCED = {"type": "function", "function": {"name": SUBMIT}}


def call(name: str, call_id: str = "c1", **arguments: Any) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def tool_reply(*calls: dict[str, Any]) -> httpx.Response:
    return chat_reply(None, tool_calls=list(calls), prompt_tokens=100, completion_tokens=50)


def submit(call_id: str = "c9", *hypotheses: dict[str, Any]) -> httpx.Response:
    return tool_reply(call(SUBMIT, call_id, hypotheses=list(hypotheses)))


def native_settings(**overrides: Any):
    return agent_settings(**{"llm_groq_native_tools": True, "llm_provider_order": ("groq",), **overrides})


def no_source(**overrides: Any):
    return native_settings(agent_hunt_source_tokens=0, **overrides)


async def hunt(script: dict[str, list], settings) -> tuple[AgentState, Any]:
    ctx, fake = build_context(script, scripted_runner({}, []), MemoryStore(), settings)
    return await hunt_node(ctx, AgentState()), fake


def tool_names(body: dict[str, Any]) -> list[str]:
    return [tool["function"]["name"] for tool in body["tools"]]


def tool_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [message for message in body["messages"] if message["role"] == "tool"]


async def test_native_hunt_reads_a_file_then_submits() -> None:
    script = {
        GROQ_HOST: [
            tool_reply(call("read_file", path="seeded/chunks.py", start_line=1, end_line=30)),
            submit("c2", CHUNK_HYPOTHESIS),
        ]
    }

    state, fake = await hunt(script, no_source())

    assert [record.hypothesis.function for record in state.hypotheses] == ["chunk"]
    first, second = (sent_body(request) for request in fake.requests)
    assert tool_names(first) == ["read_file", "search_code", "get_repo_map", "get_findings", "get_baseline", SUBMIT]
    assert first["tool_choice"] == "required"
    assert "response_format" not in first
    assert "$ref" not in json.dumps(first["tools"])
    assert second["messages"][-2] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [call("read_file", path="seeded/chunks.py", start_line=1, end_line=30)],
    }
    result = second["messages"][-1]
    assert result["role"] == "tool" and result["tool_call_id"] == "c1"
    assert result["content"].startswith("<untrusted_")
    assert "def chunk(items: list, size: int)" in result["content"]
    assert result["content"].endswith("Tool calls left: 3.")


async def test_invalid_arguments_and_unknown_tools_get_error_results_and_count_as_calls() -> None:
    script = {
        GROQ_HOST: [
            tool_reply(call("read_file", "c1", start_line=0)),
            tool_reply(call("run_shell", "c2", command="rm -rf /")),
            submit("c3", CHUNK_HYPOTHESIS),
        ]
    }

    state, fake = await hunt(script, no_source())

    assert len(state.hypotheses) == 1
    invalid, unknown = tool_messages(sent_body(fake.requests[2]))
    assert invalid["content"].startswith("error: invalid arguments: ")
    assert '"path"' in invalid["content"] and '"start_line"' in invalid["content"]
    assert unknown["content"].startswith("error: unknown tool run_shell")
    assert "rm -rf" not in unknown["content"]
    assert unknown["content"].endswith("Tool calls left: 2.")


async def test_the_tool_cap_forces_the_answer_tool_and_a_model_that_ignores_it_gets_no_answer() -> None:
    script = {
        GROQ_HOST: [
            tool_reply(call("read_file", "c1", path="seeded/chunks.py")),
            tool_reply(call("read_file", "c2", path="seeded/__init__.py")),
        ]
    }

    state, fake = await hunt(script, no_source(agent_hunt_max_tool_calls=1))

    assert state.hypotheses == []
    assert len(fake.requests) == 2
    second = sent_body(fake.requests[1])
    assert second["tool_choice"] == FORCED
    assert tool_messages(second)[-1]["content"].endswith(f"No tool calls are left: call {SUBMIT} now.")


async def test_parallel_calls_over_the_cap_are_refused_without_running() -> None:
    script = {
        GROQ_HOST: [
            tool_reply(call("read_file", "c1", path="seeded/chunks.py"), call("get_baseline", "c2")),
            submit("c3", CHUNK_HYPOTHESIS),
        ]
    }

    state, fake = await hunt(script, no_source(agent_hunt_max_tool_calls=1))

    assert len(state.hypotheses) == 1
    ran, refused = tool_messages(sent_body(fake.requests[1]))
    assert "def chunk" in ran["content"]
    assert refused["content"].startswith(f"error: no tool calls are left: call {SUBMIT} now")
    assert sent_body(fake.requests[1])["tool_choice"] == FORCED


async def test_tool_use_failed_gets_one_repair_turn(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="app.llm.controller")
    failed = httpx.Response(
        400,
        json={
            "error": {
                "message": "Tool call validation failed",
                "type": "invalid_request_error",
                "code": "tool_use_failed",
                "failed_generation": f'{{"name": "read_file", "key": "{GROQ_KEY}"',
            }
        },
    )
    script = {GROQ_HOST: [failed, submit("c1", CHUNK_HYPOTHESIS)]}

    state, fake = await hunt(script, native_settings())

    assert len(state.hypotheses) == 1
    assert sent_body(fake.requests[1])["messages"][-1] == {"role": "user", "content": INVALID_TOOL_CALL}
    logged = [record for record in caplog.records if record.getMessage() == "llm_failed_generation"]
    assert len(logged) == 1 and "[redacted]" in logged[0].failed_generation
    assert GROQ_KEY not in caplog.text


async def test_tool_use_failed_twice_ends_the_hunt_without_an_answer() -> None:
    failed = error_reply(400, "tool_use_failed")
    script = {GROQ_HOST: [failed, failed]}

    state, fake = await hunt(script, native_settings())

    assert state.hypotheses == []
    assert len(fake.requests) == 2


async def test_a_text_answer_is_accepted_when_valid_and_sent_back_once_when_not() -> None:
    answer = json.dumps(HunterAnswer.model_validate({"hypotheses": [CHUNK_HYPOTHESIS]}).model_dump(mode="json"))
    script = {GROQ_HOST: [chat_reply("I think chunk is wrong."), chat_reply(answer)]}

    state, fake = await hunt(script, native_settings())

    assert len(state.hypotheses) == 1
    assert sent_body(fake.requests[1])["messages"][-1]["content"] == TOOL_CALL_REQUIRED.format(final_tool=SUBMIT)


async def test_small_repo_prompt_contains_the_top_files_source() -> None:
    state, fake = await hunt({GROQ_HOST: [submit("c1")]}, native_settings())

    opening = sent_body(fake.requests[0])["messages"][1]["content"]
    assert "Source of the top-ranked files" in opening
    assert "seeded/chunks.py:\n<untrusted_" in opening
    assert "    1| def chunk(items: list, size: int) -> list[list]:" in opening
    assert "range(0, len(items) - size + 1, size)" in opening
    assert len(fake.requests) == 1
    assert state.hypotheses == []


async def test_big_repo_prompt_has_no_source_when_it_does_not_fit() -> None:
    _, fake = await hunt({GROQ_HOST: [submit("c1"), submit("c2")]}, no_source())

    opening = sent_body(fake.requests[0])["messages"][1]["content"]
    assert "Source of the top-ranked files" not in opening
    assert "range(0, len(items) - size + 1, size)" not in opening


async def test_an_empty_answer_without_reading_code_is_sent_back_once() -> None:
    script = {
        GROQ_HOST: [
            submit("c1"),
            tool_reply(call("read_file", "c2", path="seeded/chunks.py")),
            submit("c3"),
        ]
    }

    state, fake = await hunt(script, no_source())

    assert state.hypotheses == []
    assert len(fake.requests) == 3
    nudged = tool_messages(sent_body(fake.requests[1]))
    assert nudged[0]["tool_call_id"] == "c1"
    assert nudged[0]["content"].startswith(INSPECT_FIRST)


async def test_each_turn_logs_tool_calls_with_action_and_path_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.agent.controller")
    script = {
        GROQ_HOST: [
            tool_reply(call("read_file", "c1", path="seeded/chunks.py"), call("search_code", "c2", query="QUERY_TEXT")),
            submit("c3", CHUNK_HYPOTHESIS),
        ]
    }

    await hunt(script, no_source())

    turns = [record for record in caplog.records if record.getMessage() == "agent_tool_calls"]
    assert [(record.step, record.turn, record.tool_mode) for record in turns] == [
        ("hunt", 1, "native"),
        ("hunt", 2, "native"),
    ]
    assert turns[0].calls == [
        {"action": "read_file", "path": "seeded/chunks.py"},
        {"action": "search_code", "path": None},
    ]
    assert turns[1].calls == [{"action": SUBMIT, "path": None}]
    assert "QUERY_TEXT" not in caplog.text and "QUERY_TEXT" not in str([vars(record) for record in turns])


async def test_json_actions_take_over_when_the_native_models_are_unavailable() -> None:
    settings = agent_settings(llm_groq_native_tools=True, llm_max_retries=0, agent_hunt_source_tokens=0)
    script = {GROQ_HOST: [error_reply(503)], OPENROUTER_HOST: [chat_reply(hunt_answer(CHUNK_HYPOTHESIS))]}

    state, fake = await hunt(script, settings)

    assert len(state.hypotheses) == 1
    assert [request.url.host for request in fake.requests] == [GROQ_HOST, OPENROUTER_HOST]
    fallback = sent_body(fake.requests[1])
    assert "tools" not in fallback
    assert fallback["response_format"] == {"type": "json_object"}


async def test_native_hunt_and_verify_confirm_the_seeded_bug() -> None:
    memory, calls = MemoryStore(), []
    script = {
        GROQ_HOST: [
            submit("c1", CHUNK_HYPOTHESIS),
            tool_reply(call("submit_repro", "c2", repro={"code": CHUNK_REPRO, "rationale": "shows the bug"})),
        ]
    }
    ctx, fake = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, calls), memory, native_settings())

    await run_agent_phase(ctx, resume_state(None, []))

    assert [verdict.status for verdict in memory.verdicts] == [FindingStatus.CONFIRMED]
    assert calls and set(calls) == {CHUNK_REPRO}
    verify_body = sent_body(fake.requests[1])
    assert tool_names(verify_body)[-1] == "submit_repro"


def test_inline_schema_resolves_refs_and_drops_titles() -> None:
    schema = inline_schema(HunterAnswer.model_json_schema())

    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text and '"title"' not in text
    item = schema["properties"]["hypotheses"]["items"]
    assert item["properties"]["predicted_actual"]["properties"]["kind"]["enum"] == ["returns", "raises"]
