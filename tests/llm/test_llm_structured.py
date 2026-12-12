import json
import logging

import pytest

from app.core.errors import AppError, ErrorCode
from app.llm.controller import complete, complete_structured, provider_configs
from app.llm.model import DemoAnswer, RunBudget
from tests.agent.fakes import network_test_settings
from tests.llm.fakes import (
    GROQ_HOST,
    GROQ_MAIN,
    GROQ_SMALL,
    GROQ_SMALL_MODEL,
    OPENROUTER_HOST,
    chat_reply,
    error_reply,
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


def response_format_type(request) -> str:
    return sent_body(request)["response_format"]["type"]


async def test_json_schema_refusal_is_retried_in_json_mode_on_the_same_model(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.llm.controller")
    fake = fake_llm({GROQ_HOST: [error_reply(400, "json_validate_failed"), chat_reply(VALID)]})

    parsed, result = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed.answer == "it adds"
    assert result.attempts == 2
    assert [request.url.host for request in fake.requests] == [GROQ_HOST, GROQ_HOST]
    assert [response_format_type(request) for request in fake.requests] == ["json_schema", "json_object"]
    retry_messages = sent_body(fake.requests[1])["messages"]
    assert retry_messages[0]["role"] == "system"
    assert json.dumps(DemoAnswer.model_json_schema()) in retry_messages[0]["content"]
    assert statuses(fake.records) == ["bad_request", "ok"]
    assert fake.records[0].error_code == "json_validate_failed"
    refused = [record for record in caplog.records if record.getMessage() == "llm_json_schema_refused"]
    assert len(refused) == 1
    assert (refused[0].provider, refused[0].schema, refused[0].error_code) == (
        "groq",
        "DemoAnswer",
        "json_validate_failed",
    )
    assert fake.runtime.providers[0].breaker.failures == 0


async def test_json_schema_refusal_is_remembered_per_provider_and_schema() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(400, "json_validate_failed"), chat_reply(VALID), chat_reply(VALID)]})

    await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())
    await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert [response_format_type(request) for request in fake.requests] == ["json_schema", "json_object", "json_object"]
    assert fake.runtime.providers[0].json_schema_refused == {"DemoAnswer"}
    assert fake.runtime.providers[1].json_schema_refused == set()


async def test_json_mode_answer_still_gets_validation_and_the_repair_turn() -> None:
    wrong = json.dumps({"answer": "x", "confidence": 7})
    fake = fake_llm({GROQ_HOST: [error_reply(400), chat_reply(wrong), chat_reply(VALID)]})

    parsed, _ = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed.confidence == 0.9
    assert statuses(fake.records) == ["bad_request", "ok", "invalid_output", "ok"]
    assert [response_format_type(request) for request in fake.requests] == ["json_schema", "json_object", "json_object"]


async def test_400_in_json_mode_too_falls_back_to_the_next_provider() -> None:
    fake = fake_llm(
        {
            GROQ_HOST: [error_reply(400, "json_validate_failed"), error_reply(400, "json_validate_failed")],
            OPENROUTER_HOST: [chat_reply(VALID)],
        }
    )

    parsed, result = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed.answer == "it adds"
    assert result.provider.value == "openrouter"
    assert result.attempts == 3
    assert statuses(fake.records) == ["bad_request", "bad_request", "ok"]
    assert fake.runtime.providers[0].breaker.failures == 1


async def test_both_groq_models_get_their_own_json_mode_retry() -> None:
    fake = fake_llm(
        {GROQ_MAIN: [error_reply(400), error_reply(400)], GROQ_SMALL: [error_reply(400), chat_reply(VALID)]},
        llm_settings(llm_groq_small_model=GROQ_SMALL_MODEL, llm_provider_order=("groq",)),
    )

    parsed, result = await complete_structured(fake.runtime, user_request(), DemoAnswer, budget())

    assert parsed.answer == "it adds"
    assert result.model == GROQ_SMALL_MODEL
    assert [response_format_type(request) for request in fake.requests] == [
        "json_schema",
        "json_object",
        "json_schema",
        "json_object",
    ]


async def test_plain_request_400_is_not_retried() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(400)], OPENROUTER_HOST: [chat_reply("hi")]})

    result = await complete(fake.runtime, user_request(), budget())

    assert result.provider.value == "openrouter"
    assert len(fake.requests) == 2
    assert fake.runtime.providers[0].json_schema_refused == set()


def test_network_test_settings_configure_both_groq_models(tmp_path) -> None:
    settings = network_test_settings(tmp_path, "gsk_unit_test_key")

    configs = provider_configs(settings)

    assert [(config.name.value, config.model, config.tier.value) for config in configs] == [
        ("groq", settings.llm_groq_model, "main"),
        ("groq", settings.llm_groq_small_model, "small"),
    ]
    assert all(config.api_key.get_secret_value() == "gsk_unit_test_key" for config in configs)
    assert all(config.json_schema for config in configs)
    assert settings.openrouter_api_key is None
