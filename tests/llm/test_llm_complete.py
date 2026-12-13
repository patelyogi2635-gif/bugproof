import asyncio
import logging

import httpx
import pytest

from app.core.errors import AppError, ErrorCode
from app.llm.controller import complete, estimate_prompt_tokens, new_run_budget
from app.llm.model import CallRecord, CallStatus, ModelTier, ProviderName, RunBudget
from tests.llm.fakes import (
    GROQ_HOST,
    GROQ_KEY,
    GROQ_MAIN,
    GROQ_MAIN_MODEL,
    GROQ_SMALL,
    GROQ_SMALL_MODEL,
    HANG_S,
    OPENROUTER_HOST,
    OPENROUTER_KEY,
    START_TIME,
    chat_reply,
    error_reply,
    fake_llm,
    hosts,
    llm_settings,
    sent_body,
    statuses,
    user_request,
)


def budget_for(settings_limit: int = 200_000) -> RunBudget:
    return RunBudget(run_id=None, limit=settings_limit)


async def test_normal_call_uses_groq_and_charges_real_usage() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply("answer", prompt_tokens=11, completion_tokens=4)]})
    budget = budget_for()

    result = await complete(fake.runtime, user_request(), budget)

    assert result.content == "answer"
    assert result.provider == ProviderName.GROQ
    assert result.attempts == 1
    assert budget.used == 15
    assert budget.reserved == 0
    assert statuses(fake.records) == ["ok"]
    record = fake.records[0]
    assert (record.prompt_tokens, record.completion_tokens, record.charged_tokens) == (11, 4, 15)
    request = fake.requests[0]
    assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {GROQ_KEY}"
    assert sent_body(request)["model"] == "openai/gpt-oss-120b"


async def test_429_falls_back_and_pauses_the_provider_for_retry_after() -> None:
    fake = fake_llm(
        {
            GROQ_HOST: [error_reply(429, headers={"retry-after": "7"}), chat_reply("from groq")],
            OPENROUTER_HOST: [chat_reply("from openrouter"), chat_reply("again openrouter")],
        }
    )

    first = await complete(fake.runtime, user_request(), budget_for())
    second = await complete(fake.runtime, user_request(), budget_for())
    fake.clock.now += 8
    third = await complete(fake.runtime, user_request(), budget_for())

    assert (first.provider, first.attempts) == (ProviderName.OPENROUTER, 2)
    assert second.content == "again openrouter"
    assert third.content == "from groq"
    assert hosts(fake.requests) == [GROQ_HOST, OPENROUTER_HOST, OPENROUTER_HOST, GROQ_HOST]
    assert statuses(fake.records) == ["rate_limited", "ok", "ok", "ok"]
    assert fake.clock.sleeps == []
    assert sent_body(fake.requests[1])["provider"]["data_collection"] == "deny"
    assert fake.requests[1].headers["authorization"] == f"Bearer {OPENROUTER_KEY}"


async def test_429_without_retry_after_pauses_for_the_default() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(429)], OPENROUTER_HOST: [chat_reply()]})

    await complete(fake.runtime, user_request(), budget_for())

    assert fake.runtime.providers[0].paused_until == START_TIME + 30.0


async def test_server_error_is_retried_with_backoff() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(503), chat_reply("recovered")]})

    result = await complete(fake.runtime, user_request(), budget_for())

    assert result.content == "recovered"
    assert result.attempts == 2
    assert statuses(fake.records) == ["upstream_error", "ok"]
    assert [record.attempt for record in fake.records] == [0, 1]
    assert len(fake.clock.sleeps) == 1
    assert 0.5 <= fake.clock.sleeps[0] <= 1.0


async def test_server_retry_after_is_honoured_when_short() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(503, headers={"retry-after": "3"}), chat_reply()]})

    await complete(fake.runtime, user_request(), budget_for())

    assert fake.clock.sleeps == [3.0]


async def test_long_server_retry_after_falls_back_at_once() -> None:
    fake = fake_llm(
        {GROQ_HOST: [error_reply(503, headers={"retry-after": "120"})], OPENROUTER_HOST: [chat_reply("fallback")]}
    )

    result = await complete(fake.runtime, user_request(), budget_for())

    assert result.content == "fallback"
    assert fake.clock.sleeps == []


async def test_a_timeout_is_retried_once_per_model_then_falls_back_and_charges_the_prompt() -> None:
    timeout = httpx.ReadTimeout("slow")
    fake = fake_llm({GROQ_HOST: [timeout, timeout, timeout], OPENROUTER_HOST: [chat_reply("ok", usage=False)]})
    request = user_request()
    budget = budget_for()
    prompt = estimate_prompt_tokens(request, 3.0)

    result = await complete(fake.runtime, request, budget)

    assert result.provider == ProviderName.OPENROUTER
    assert result.attempts == 3
    assert statuses(fake.records) == ["timeout", "timeout", "ok"]
    assert budget.used == 2 * prompt + (prompt + 2000)
    assert fake.records[0].charged_tokens == prompt
    assert len(fake.script[GROQ_HOST]) == 1


async def test_timeout_retries_can_be_turned_off_while_server_errors_still_retry() -> None:
    timeout = httpx.ReadTimeout("slow")
    settings = llm_settings(llm_max_timeout_retries=0)
    fake = fake_llm(
        {GROQ_HOST: [error_reply(503), timeout, chat_reply("late")], OPENROUTER_HOST: [chat_reply("fallback")]},
        settings,
    )

    result = await complete(fake.runtime, user_request(), budget_for())

    assert result.content == "fallback"
    assert statuses(fake.records) == ["upstream_error", "timeout", "ok"]


async def test_whole_call_timeout_stops_a_hanging_provider() -> None:
    settings = llm_settings(llm_read_timeout_s=0.05, llm_call_timeout_s=0.1, llm_max_retries=0)
    fake = fake_llm({GROQ_HOST: [HANG_S], OPENROUTER_HOST: [chat_reply("fallback")]}, settings)

    result = await complete(fake.runtime, user_request(), budget_for())

    assert result.content == "fallback"
    assert statuses(fake.records) == ["timeout", "ok"]


async def test_connection_errors_are_upstream_errors() -> None:
    error = httpx.ConnectError("refused")
    fake = fake_llm({GROQ_HOST: [error, error, error], OPENROUTER_HOST: [chat_reply()]})

    await complete(fake.runtime, user_request(), budget_for())

    assert fake.records[0].error_code == "ConnectError"
    assert statuses(fake.records)[:3] == ["upstream_error"] * 3


async def test_all_providers_down_raises_llm_unavailable() -> None:
    fake = fake_llm(
        {
            GROQ_HOST: [error_reply(429, headers={"retry-after": "12"})],
            OPENROUTER_HOST: [error_reply(400, code="model_not_found")],
        }
    )

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), budget_for())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert caught.value.details["providers"] == [
        {
            "provider": "groq",
            "model": GROQ_MAIN_MODEL,
            "status": "rate_limited",
            "error_code": None,
            "attempts": 1,
        },
        {
            "provider": "openrouter",
            "model": "recursive/flint-v1.1:free",
            "status": "bad_request",
            "error_code": "model_not_found",
            "attempts": 1,
        },
    ]
    assert caught.value.details["retry_after_s"] == 12


async def test_no_configured_provider_fails_cleanly(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.llm.controller")
    fake = fake_llm({}, llm_settings(groq_api_key=None, openrouter_api_key=None))

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), budget_for())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert caught.value.details == {"reason": "no_provider_configured"}
    logged = [record for record in caplog.records if record.getMessage() == "llm_no_providers_configured"]
    assert len(logged) == 1
    assert logged[0].levelno == logging.ERROR
    assert logged[0].provider_order == ["groq", "openrouter"]
    assert logged[0].step == "test"
    assert fake.requests == []


async def test_auth_failure_opens_the_breaker_for_the_auth_cooldown() -> None:
    fake = fake_llm({GROQ_HOST: [error_reply(401)], OPENROUTER_HOST: [chat_reply(), chat_reply()]})

    await complete(fake.runtime, user_request(), budget_for())
    await complete(fake.runtime, user_request(), budget_for())

    assert hosts(fake.requests) == [GROQ_HOST, OPENROUTER_HOST, OPENROUTER_HOST]
    assert fake.runtime.providers[0].breaker.open_until == START_TIME + 600.0
    assert statuses(fake.records) == ["auth_failed", "ok", "ok"]


async def test_breaker_opens_then_half_open_probe_closes_it() -> None:
    fake = fake_llm(
        {
            GROQ_HOST: [error_reply(500), error_reply(500), error_reply(500), chat_reply("groq is back")],
            OPENROUTER_HOST: [chat_reply("fallback 1"), chat_reply("fallback 2")],
        }
    )
    groq = fake.runtime.providers[0]

    first = await complete(fake.runtime, user_request(), budget_for())
    assert first.content == "fallback 1"
    assert groq.breaker.open_until > fake.clock.now

    second = await complete(fake.runtime, user_request(), budget_for())
    assert second.content == "fallback 2"

    fake.clock.now = groq.breaker.open_until
    third = await complete(fake.runtime, user_request(), budget_for())
    assert third.content == "groq is back"
    assert groq.breaker.failures == 0
    assert groq.breaker.open_until == 0.0
    assert hosts(fake.requests).count(GROQ_HOST) == 4


async def test_budget_exhausted_refuses_before_any_http_call() -> None:
    fake = fake_llm({})
    budget = RunBudget(run_id=None, limit=1000, used=900)

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), budget)

    assert caught.value.code == ErrorCode.LLM_BUDGET_EXCEEDED
    assert caught.value.details["reason"] == "run_budget_exhausted"
    assert fake.requests == []
    assert statuses(fake.records) == ["budget_exceeded"]
    assert fake.records[0].provider is None
    assert budget.reserved == 0


async def test_prompt_too_large_is_refused() -> None:
    fake = fake_llm({})

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request("x" * 30_000), budget_for())

    assert caught.value.details["reason"] == "prompt_too_large"
    assert fake.requests == []


async def test_requested_max_tokens_is_capped_by_settings() -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply()]})

    await complete(fake.runtime, user_request(max_tokens=50_000), budget_for())

    assert sent_body(fake.requests[0])["max_tokens"] == 2000


async def test_prompt_with_a_configured_secret_is_never_sent(caplog: pytest.LogCaptureFixture) -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply()]})

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(f"here is a key: {OPENROUTER_KEY}"), budget_for())

    assert caught.value.code == ErrorCode.INTERNAL_ERROR
    assert fake.requests == []
    assert OPENROUTER_KEY not in caplog.text
    assert OPENROUTER_KEY not in str(caught.value.details)


async def test_api_keys_never_reach_logs_records_or_errors(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    fake = fake_llm(
        {
            GROQ_HOST: [error_reply(401), chat_reply()],
            OPENROUTER_HOST: [error_reply(500), error_reply(500), error_reply(500), chat_reply()],
        }
    )

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), budget_for())

    dumped = " ".join(record.model_dump_json() for record in fake.records)
    for key in (GROQ_KEY, OPENROUTER_KEY):
        assert key not in caplog.text
        assert key not in dumped
        assert key not in str(caught.value.details)
        assert key not in repr(fake.runtime)
    assert "What does f do?" not in caplog.text


async def test_recorder_failure_never_fails_the_call(caplog: pytest.LogCaptureFixture) -> None:
    fake = fake_llm({GROQ_HOST: [chat_reply("fine")]})

    async def broken(record: CallRecord) -> None:
        raise AppError(ErrorCode.DB_UNAVAILABLE, "down")

    fake.runtime.recorder = broken
    result = await complete(fake.runtime, user_request(), budget_for())

    assert result.content == "fine"
    assert "llm_call_record_failed" in caplog.text


async def test_local_rate_limit_waits_when_short_and_falls_back_when_long() -> None:
    settings = llm_settings(llm_groq_rpm=1, llm_max_wait_s=20.0)
    fake = fake_llm({GROQ_HOST: [chat_reply("one")], OPENROUTER_HOST: [chat_reply("two")]}, settings)

    first = await complete(fake.runtime, user_request(), budget_for())
    second = await complete(fake.runtime, user_request(), budget_for())

    assert (first.content, second.content) == ("one", "two")
    assert fake.clock.sleeps == []
    assert statuses(fake.records) == ["ok", "ok"]


async def test_local_rate_limit_short_wait_is_slept() -> None:
    settings = llm_settings(llm_groq_rpm=6, llm_max_wait_s=20.0)
    fake = fake_llm({GROQ_HOST: [chat_reply() for _ in range(7)]}, settings)

    for _ in range(7):
        await complete(fake.runtime, user_request(), budget_for())

    assert len(fake.clock.sleeps) == 1
    assert fake.clock.sleeps[0] == pytest.approx(10.0)


async def test_concurrent_calls_never_exceed_tpm_or_the_run_budget() -> None:
    request = user_request()
    max_tokens = 50
    estimate = estimate_prompt_tokens(request, 3.0) + max_tokens
    settings = llm_settings(
        llm_max_prompt_tokens=100,
        agent_enabled=False,
        llm_max_output_tokens=max_tokens,
        llm_groq_tpm=3 * estimate + 1,
        llm_groq_rpm=1000,
        llm_max_wait_s=0.0,
    )
    exact = {"prompt_tokens": estimate, "completion_tokens": 0}
    fake = fake_llm(
        {
            GROQ_HOST: [chat_reply(**exact) for _ in range(20)],
            OPENROUTER_HOST: [chat_reply(**exact) for _ in range(20)],
        },
        settings,
    )
    budget = new_run_budget(settings).model_copy(update={"limit": 10 * estimate})

    results = await asyncio.gather(
        *(complete(fake.runtime, request, budget) for _ in range(20)), return_exceptions=True
    )

    successes = [result for result in results if not isinstance(result, BaseException)]
    refused = [result for result in results if isinstance(result, AppError)]
    assert len(successes) == 10
    assert len(refused) == 10
    assert all(error.code == ErrorCode.LLM_BUDGET_EXCEEDED for error in refused)
    assert hosts(fake.requests).count(GROQ_HOST) == 3
    assert budget.used == 10 * estimate
    assert budget.reserved == 0
    assert sum(record.charged_tokens for record in fake.records) == budget.used
    assert all(record.status in {CallStatus.OK, CallStatus.BUDGET_EXCEEDED} for record in fake.records)


def two_model_settings(**overrides: object):
    return llm_settings(llm_groq_small_model=GROQ_SMALL_MODEL, **overrides)


async def test_rate_limited_main_model_falls_back_to_the_small_groq_model() -> None:
    fake = fake_llm(
        {GROQ_MAIN: [error_reply(429, headers={"retry-after": "12"})], GROQ_SMALL: [chat_reply("small answer")]},
        two_model_settings(),
    )

    result = await complete(fake.runtime, user_request(), budget_for())

    assert (result.provider, result.model, result.content) == (ProviderName.GROQ, GROQ_SMALL_MODEL, "small answer")
    assert [sent_body(request)["model"] for request in fake.requests] == [GROQ_MAIN_MODEL, GROQ_SMALL_MODEL]
    main, small, _ = fake.runtime.providers
    assert main.paused_until == START_TIME + 12.0 and small.paused_until == 0.0
    assert [(record.model, record.status) for record in fake.records] == [
        (GROQ_MAIN_MODEL, CallStatus.RATE_LIMITED),
        (GROQ_SMALL_MODEL, CallStatus.OK),
    ]


async def test_small_tier_request_starts_at_the_small_model() -> None:
    fake = fake_llm({GROQ_SMALL: [chat_reply("triaged")]}, two_model_settings())

    result = await complete(fake.runtime, user_request(tier=ModelTier.SMALL), budget_for())

    assert result.model == GROQ_SMALL_MODEL
    assert hosts(fake.requests) == [GROQ_HOST]


async def test_small_tier_falls_back_to_the_main_model_then_openrouter() -> None:
    fake = fake_llm(
        {GROQ_SMALL: [error_reply(429)], GROQ_MAIN: [error_reply(429)], OPENROUTER_HOST: [chat_reply("fallback")]},
        two_model_settings(),
    )

    result = await complete(fake.runtime, user_request(tier=ModelTier.SMALL), budget_for())

    assert result.provider == ProviderName.OPENROUTER
    assert [sent_body(request)["model"] for request in fake.requests][:2] == [GROQ_SMALL_MODEL, GROQ_MAIN_MODEL]


async def test_unavailable_error_names_each_model() -> None:
    fake = fake_llm(
        {GROQ_MAIN: [error_reply(429)], GROQ_SMALL: [error_reply(429)], OPENROUTER_HOST: [error_reply(429)]},
        two_model_settings(),
    )

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), budget_for())

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert [entry["model"] for entry in caught.value.details["providers"]] == [
        GROQ_MAIN_MODEL,
        GROQ_SMALL_MODEL,
        "recursive/flint-v1.1:free",
    ]
