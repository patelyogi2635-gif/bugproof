import json

import pytest

from app.core.errors import AppError, ErrorCode
from app.llm.controller import complete_structured
from app.llm.model import DemoAnswer, RunBudget
from tests.llm.fakes import (
    GROQ_HOST,
    OPENROUTER_HOST,
    chat_reply,
    fake_llm,
    llm_settings,
    sent_body,
    statuses,
    user_request,
)

VALID = json.dumps({"answer": "it adds", "confidence": 0.9})


def budget() -> RunBudget:
    return RunBudget(run_id=None, limit=200_000)


async def test_valid_answer_is_parsed_and_the_schema_is_sent() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply(VALID)]})

    parsed, result = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed == DemoAnswer(answer="it adds", confidence=0.9)
    assert result.attempts == 1
    response_format = sent_body(fake.requests[0])["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["name"] == "DemoAnswer"
    assert response_format["json_schema"]["schema"] == DemoAnswer.model_json_schema()


async def test_invalid_json_gets_one_repair_turn_then_succeeds() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply("Sure! Here it is: {answer: oops"), chat_reply(f"```json\n{VALID}\n```")]})
    run_budget = budget()

    parsed, _ = await complete_structured(fake.runtime, user_request(), DemoAnswer, run_budget)

    assert parsed.answer == "it adds"
    assert statuses(fake.records) == ["ok", "invalid_output", "ok"]
    repair = sent_body(fake.requests[1])["messages"]
    assert repair[-2] == {"role": "assistant", "content": "Sure! Here it is: {answer: oops"}
    assert repair[-1]["role"] == "user"
    assert "did not match the required JSON schema" in repair[-1]["content"]
    assert run_budget.used == 30


async def test_schema_violation_is_explained_in_the_repair_turn() -> None:
    wrong = json.dumps({"answer": "x", "confidence": 7})
    fake = fake_llm({GROQ_HOST: [chat_reply(wrong), chat_reply(VALID)]})

    await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    repair_text = sent_body(fake.requests[1])["messages"][-1]["content"]
    assert "confidence" in repair_text
    assert "less_than_equal" in repair_text


async def test_invalid_twice_fails_cleanly() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply("nope"), chat_reply('{"answer": 3}')]})

    with pytest.raises(AppError) as caught:
        await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert caught.value.code == ErrorCode.LLM_INVALID_OUTPUT
    assert caught.value.details["provider"] == "groq"
    assert caught.value.details["step"] == "test"
    assert 1 <= len(caught.value.details["errors"]) <= 10
    assert all(set(error) == {"loc", "msg", "type"} for error in caught.value.details["errors"])
    assert statuses(fake.records) == ["ok", "invalid_output", "ok", "invalid_output"]
    assert len(fake.requests) == 2


async def test_repair_echo_is_capped() -> None:
    settings = llm_settings(llm_max_repair_chars=100)
    fake = fake_llm({GROQ_HOST: [chat_reply("x" * 5000), chat_reply(VALID)]}, settings)

    await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert len(sent_body(fake.requests[1])["messages"][-2]["content"]) == 100


async def test_repair_can_be_answered_by_the_fallback_provider() -> None:
    settings = llm_settings(llm_max_wait_s=0.0)
    fake = fake_llm({GROQ_HOST: [chat_reply("bad")], OPENROUTER_HOST: [chat_reply(VALID)]}, settings)
    fake.runtime.providers[0].limiter.requests = 1

    parsed, result = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed.confidence == 0.9
    assert result.provider.value == "openrouter"


async def test_empty_answer_counts_as_invalid() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply(None), chat_reply(VALID)]})

    parsed, _ = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed.answer == "it adds"
