import json

import httpx
import pytest

import app.llm.__main__ as cli
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.llm.controller import (
    build_llm_runtime,
    build_request_body,
    complete,
    free_model_ids,
    probe_openrouter,
    provider_configs,
    provider_error_message,
)
from app.llm.model import CallStatus, LLMRuntime, RunBudget
from tests.llm.fakes import (
    GROQ_HOST,
    GROQ_KEY,
    OPENROUTER_HOST,
    OPENROUTER_KEY,
    chat_reply,
    error_reply,
    fake_llm,
    llm_settings,
    scripted_transport,
    sent_body,
    user_request,
)

POLICY_MESSAGE = "No endpoints found matching your data policy (Free model training)."
PARAMS_MESSAGE = "No endpoints found that can handle the requested parameters."


def models_reply(*entries: tuple[str, list[str]]) -> httpx.Response:
    data = [{"id": model_id, "supported_parameters": parameters} for model_id, parameters in entries]
    return httpx.Response(200, json={"data": data})


def message_reply(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": status, "message": message}})


def test_error_message_is_cleaned_redacted_and_capped() -> None:
    payload = {"error": {"message": f"bad\x00key\n\t{GROQ_KEY}   end " + "x" * 500}}

    message = provider_error_message(payload, [GROQ_KEY], 60)

    assert message is not None
    assert message.startswith("bad key [redacted] end x")
    assert GROQ_KEY not in message
    assert len(message) == 60
    assert "\x00" not in message


@pytest.mark.parametrize("payload", [None, [], {"error": "text"}, {"error": {"message": 5}}, {"error": {}}])
def test_error_message_missing(payload: object) -> None:
    assert provider_error_message(payload, [], 100) is None


def test_free_model_ids_filters_and_prefers_response_format() -> None:
    payload = {
        "data": [
            {"id": "a/plain:free", "supported_parameters": ["tools"]},
            {"id": "b/paid", "supported_parameters": ["response_format"]},
            {"id": "c/structured:free", "supported_parameters": ["response_format"]},
            {"id": "~d/alias:free"},
            {"id": 7},
            "junk",
            {"id": "e/no-params:free"},
        ]
    }

    assert free_model_ids(payload) == ["c/structured:free", "a/plain:free", "e/no-params:free"]
    assert free_model_ids({"data": "x"}) == []
    assert free_model_ids(None) == []


def test_openrouter_default_uses_json_mode_and_still_denies() -> None:
    config = provider_configs(llm_settings())[1]
    body = build_request_body(config, user_request(response_schema={"type": "object"}), 50)

    assert config.model == "recursive/flint-v1.1:free"
    assert body["response_format"] == {"type": "json_object"}
    assert body["provider"] == {"data_collection": "deny", "require_parameters": True}


async def test_4xx_message_is_shown_only_when_enabled_and_never_recorded() -> None:
    settings = llm_settings(groq_api_key=None)
    hidden = fake_llm({OPENROUTER_HOST: [message_reply(404, POLICY_MESSAGE)]}, settings)
    shown = fake_llm({OPENROUTER_HOST: [message_reply(404, POLICY_MESSAGE)]}, settings)
    shown.runtime.show_provider_errors = True

    with pytest.raises(AppError) as hidden_error:
        await complete(hidden.runtime, user_request(), RunBudget(run_id=None, limit=100_000))
    with pytest.raises(AppError) as shown_error:
        await complete(shown.runtime, user_request(), RunBudget(run_id=None, limit=100_000))

    assert "message" not in hidden_error.value.details["providers"][0]
    assert shown_error.value.details["providers"][0]["message"] == POLICY_MESSAGE
    assert shown_error.value.code == ErrorCode.LLM_UNAVAILABLE
    assert POLICY_MESSAGE not in " ".join(record.model_dump_json() for record in shown.records)


async def test_5xx_message_is_not_shown() -> None:
    settings = llm_settings(groq_api_key=None, llm_max_retries=0)
    fake = fake_llm({OPENROUTER_HOST: [message_reply(500, "internal trace")]}, settings)
    fake.runtime.show_provider_errors = True

    with pytest.raises(AppError) as caught:
        await complete(fake.runtime, user_request(), RunBudget(run_id=None, limit=100_000))

    assert "message" not in caught.value.details["providers"][0]


def probe_runtime(script: dict, requests: list[httpx.Request], settings: Settings | None = None) -> LLMRuntime:
    return build_llm_runtime(
        settings or llm_settings(), transport=scripted_transport(script, requests), show_provider_errors=True
    )


async def test_probe_tries_configured_model_first_and_reports_reasons() -> None:
    requests: list[httpx.Request] = []
    runtime = probe_runtime(
        {
            OPENROUTER_HOST: [
                models_reply(
                    ("x/blocked:free", ["response_format"]),
                    ("recursive/flint-v1.1:free", ["response_format"]),
                    ("y/works:free", []),
                ),
                chat_reply('{"ok": true}'),
                message_reply(404, POLICY_MESSAGE),
                chat_reply('{"ok": true}'),
            ]
        },
        requests,
    )
    try:
        results = await probe_openrouter(runtime, 8)
    finally:
        await runtime.http.aclose()

    assert [(result.model, result.status) for result in results] == [
        ("recursive/flint-v1.1:free", CallStatus.OK),
        ("x/blocked:free", CallStatus.BAD_REQUEST),
        ("y/works:free", CallStatus.OK),
    ]
    assert results[1].message == POLICY_MESSAGE
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/v1/models"
    for request in requests[1:]:
        assert sent_body(request)["provider"] == {"data_collection": "deny", "require_parameters": True}


async def test_probe_falls_back_to_json_mode_when_json_schema_is_refused() -> None:
    requests: list[httpx.Request] = []
    settings = llm_settings(llm_openrouter_json_schema=True)
    runtime = probe_runtime(
        {
            OPENROUTER_HOST: [
                models_reply(),
                message_reply(404, PARAMS_MESSAGE),
                chat_reply('{"ok": true}'),
            ]
        },
        requests,
        settings,
    )
    try:
        results = await probe_openrouter(runtime, 8)
    finally:
        await runtime.http.aclose()

    assert len(results) == 1
    assert (results[0].status, results[0].json_mode) == (CallStatus.OK, "json_object")
    assert sent_body(requests[1])["response_format"]["type"] == "json_schema"
    assert sent_body(requests[2])["response_format"] == {"type": "json_object"}
    assert sent_body(requests[2])["provider"]["data_collection"] == "deny"


async def test_probe_respects_the_limit_and_stops_at_429() -> None:
    requests: list[httpx.Request] = []
    runtime = probe_runtime(
        {
            OPENROUTER_HOST: [
                models_reply(("a/one:free", []), ("b/two:free", []), ("c/three:free", [])),
                error_reply(429),
            ]
        },
        requests,
    )
    try:
        results = await probe_openrouter(runtime, 3)
    finally:
        await runtime.http.aclose()

    assert [result.status for result in results] == [CallStatus.RATE_LIMITED]
    assert len(requests) == 2


async def test_probe_without_key_or_with_broken_list_fails_cleanly() -> None:
    no_key = probe_runtime({}, [], llm_settings(openrouter_api_key=None))
    broken = probe_runtime({OPENROUTER_HOST: [httpx.Response(500, text="oops")]}, [])
    try:
        with pytest.raises(AppError) as missing:
            await probe_openrouter(no_key, 3)
        with pytest.raises(AppError) as failed:
            await probe_openrouter(broken, 3)
    finally:
        await no_key.http.aclose()
        await broken.http.aclose()

    assert missing.value.code == ErrorCode.LLM_UNAVAILABLE
    assert failed.value.code == ErrorCode.UPSTREAM_FAILED


def use_script(monkeypatch: pytest.MonkeyPatch, script: dict, requests: list[httpx.Request]) -> None:
    def build(settings: Settings, **kwargs: object) -> LLMRuntime:
        return build_llm_runtime(settings, transport=scripted_transport(script, requests), **kwargs)

    monkeypatch.setattr(cli, "build_llm_runtime", build)


def test_cli_probe_prints_working_models(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("BUGPROOF_OPENROUTER_API_KEY", OPENROUTER_KEY)
    script = {
        OPENROUTER_HOST: [
            models_reply(("x/blocked:free", [])),
            chat_reply('{"ok": true}'),
            message_reply(404, POLICY_MESSAGE),
        ]
    }
    use_script(monkeypatch, script, [])

    assert cli.main(["--probe-openrouter"]) == 0

    out = capsys.readouterr().out
    assert "working under data_collection=deny: recursive/flint-v1.1:free (json_object)" in out
    assert POLICY_MESSAGE in out


def test_cli_probe_with_no_working_model_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BUGPROOF_OPENROUTER_API_KEY", OPENROUTER_KEY)
    use_script(monkeypatch, {OPENROUTER_HOST: [models_reply(), message_reply(404, POLICY_MESSAGE)]}, [])

    assert cli.main(["--probe-openrouter", "--json"]) == 1

    printed = json.loads(capsys.readouterr().out)
    assert printed[0]["message"] == POLICY_MESSAGE


def test_cli_shows_the_providers_4xx_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BUGPROOF_OPENROUTER_API_KEY", OPENROUTER_KEY)
    use_script(monkeypatch, {OPENROUTER_HOST: [message_reply(404, f"{POLICY_MESSAGE} {OPENROUTER_KEY}")]}, [])

    assert cli.main(["hi", "--provider", "openrouter"]) == 1

    err = capsys.readouterr().err
    assert POLICY_MESSAGE in err
    assert OPENROUTER_KEY not in err


@pytest.mark.parametrize("argv", [[], ["--probe-openrouter", "--probe-limit", "0"]])
def test_cli_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(argv) == 2


def test_cli_probe_needs_the_openrouter_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BUGPROOF_GROQ_API_KEY", GROQ_KEY)

    assert cli.main(["--probe-openrouter"]) == 2
    assert GROQ_HOST not in capsys.readouterr().out
