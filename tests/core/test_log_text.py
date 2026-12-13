import io
import json
import logging
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.logging import TEXT_TRACEBACK_PREFIX, format_text_line, run_id_var, setup_logging

CREATED = datetime(2026, 12, 13, 10, 45, 57, 123000, tzinfo=UTC).timestamp()
RUN_ID = "3f2a9c1e-7b6d-4c1a-9e2f-0123456789ab"


def record(
    message: str = "worker_started", name: str = "app.worker", exc_info: Any = None, **extra: Any
) -> logging.LogRecord:
    entry = logging.LogRecord(name, logging.INFO, __file__, 1, message, (), exc_info)
    entry.created = CREATED
    for key, value in extra.items():
        setattr(entry, key, value)
    return entry


def line(entry: logging.LogRecord, request_id: str | None = None, run_id: str | None = None, cap: int = 300) -> str:
    return format_text_line(entry, request_id, run_id, cap, UTC)


@pytest.fixture
def text_stream(app: FastAPI) -> Iterator[io.StringIO]:
    stream = io.StringIO()
    setup_logging(Settings(_env_file=None, log_format="text"), stream)
    yield stream
    setup_logging(Settings(_env_file=None))


def test_golden_text_line() -> None:
    entry = record(worker_id="host:1234:ab12", max_jobs=2)

    assert line(entry) == "2026-12-13T10:45:57 [INFO] [app.worker] worker_started — max_jobs=2 worker_id=host:1234:ab12"


def test_golden_text_line_with_ids_and_value_types() -> None:
    entry = record("llm_call", "app.llm.controller", status="ok", tokens=None, cached=True, models=["a", "b"])

    assert line(entry, "client-id-123456", RUN_ID) == (
        "2026-12-13T10:45:57 [INFO] [app.llm.controller] llm_call — rid=client-i run=3f2a9c1e "
        'cached=true models="[\\"a\\", \\"b\\"]" status=ok tokens=null'
    )


def test_a_record_without_fields_has_no_separator() -> None:
    assert line(record("worker_stopped")) == "2026-12-13T10:45:57 [INFO] [app.worker] worker_stopped"


def test_values_with_spaces_are_quoted_and_empty_values_visible() -> None:
    entry = record(hint="set BUGPROOF_DATABASE_URL", empty="", pair="a=b")

    assert line(entry).endswith(' — empty="" hint="set BUGPROOF_DATABASE_URL" pair="a=b"')


def test_newlines_and_control_characters_cannot_forge_lines() -> None:
    forged = "x\n2026-12-13T10:45:58 [ERROR] [app.worker] forged — run=deadbeef"
    entry = record("event\r\nfake [ERROR]", path=forged, color="\x1b[31mred", separator="a b", tab="a\tb", nul="a\x00b")

    rendered = line(entry, "id\nwith-newline")

    assert "\n" not in rendered and "\r" not in rendered and "\x1b" not in rendered and " " not in rendered
    assert "event\\r\\nfake [ERROR]" in rendered
    assert 'path="x\\n2026-12-13T10:45:58 [ERROR]' in rendered
    assert "color=\\x1b[31mred" in rendered
    assert "separator=a\\u2028b" in rendered
    assert "tab=a\\tb" in rendered and "nul=a\\x00b" in rendered
    assert "rid=id\\nwith" in rendered


def test_each_value_and_the_message_are_capped() -> None:
    entry = record("m" * 500, detail="d" * 1000)

    rendered = line(entry, cap=50)

    assert f"] {'m' * 50}... — " in rendered
    assert rendered.endswith(f"detail={'d' * 50}...")


def test_exception_traceback_follows_on_prefixed_lines() -> None:
    try:
        raise ValueError("bad value\n2026-12-13T10:45:58 [INFO] [app] forged")
    except ValueError:
        entry = record("unhandled_error", "app.core.errors", sys.exc_info(), path="/boom")

    first, *rest = line(entry).split("\n")

    assert first == "2026-12-13T10:45:57 [INFO] [app.core.errors] unhandled_error — path=/boom"
    assert rest[0] == f"{TEXT_TRACEBACK_PREFIX}Traceback (most recent call last):"
    assert all(part.startswith(TEXT_TRACEBACK_PREFIX) for part in rest)
    assert f"{TEXT_TRACEBACK_PREFIX}2026-12-13T10:45:58 [INFO] [app] forged" in rest


def test_extras_cannot_override_the_core_fields_and_only_real_exceptions_print_a_traceback() -> None:
    entry = record(level="FAKE", request_id="spoofed", time="never", exception="none")

    assert line(entry) == "2026-12-13T10:45:57 [INFO] [app.worker] worker_started \u2014 exception=none"


def test_text_handler_formats_app_and_uvicorn_lines() -> None:
    stream = io.StringIO()
    setup_logging(Settings(_env_file=None, log_format="text"), stream)
    token = run_id_var.set(RUN_ID)
    try:
        logging.getLogger("app.worker").info("job_claimed", extra={"attempt": 1})
        logging.getLogger("uvicorn.error").info("Waiting for application startup.")
    finally:
        run_id_var.reset(token)
        setup_logging(Settings(_env_file=None))

    app_line, uvicorn_line = stream.getvalue().splitlines()
    assert app_line.endswith(" [INFO] [app.worker] job_claimed — run=3f2a9c1e attempt=1")
    assert uvicorn_line.endswith(" [INFO] [uvicorn.error] Waiting for application startup. — run=3f2a9c1e")
    assert datetime.strptime(app_line[:19], "%Y-%m-%dT%H:%M:%S")


def test_text_handler_prints_the_traceback_below_the_record() -> None:
    stream = io.StringIO()
    setup_logging(Settings(_env_file=None, log_format="text"), stream)
    try:
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logging.getLogger("app.test").exception("unhandled_error")
    finally:
        setup_logging(Settings(_env_file=None))

    lines = stream.getvalue().splitlines()
    assert lines[0].endswith(" [ERROR] [app.test] unhandled_error")
    assert lines[-1] == f"{TEXT_TRACEBACK_PREFIX}RuntimeError: boom"


async def test_request_lines_carry_the_short_request_id(client: AsyncClient, text_stream: io.StringIO) -> None:
    await client.get("/health", headers={"X-Request-ID": "client-id-1"})

    [completed] = [entry for entry in text_stream.getvalue().splitlines() if "] request_completed" in entry]
    assert " [INFO] [app.core.middleware] request_completed — rid=client-i " in completed
    assert "method=GET" in completed and "path=/health" in completed and "status=200" in completed


def test_json_format_is_unchanged() -> None:
    stream = io.StringIO()
    setup_logging(Settings(_env_file=None, log_format="json"), stream)
    try:
        logging.getLogger("app.worker").info("worker_started", extra={"worker_id": "w\n1", "max_jobs": 2})
    finally:
        setup_logging(Settings(_env_file=None))

    [payload] = [json.loads(entry) for entry in stream.getvalue().splitlines()]
    assert set(payload) == {"time", "level", "logger", "message", "request_id", "run_id", "worker_id", "max_jobs"}
    assert payload["worker_id"] == "w\n1"
    assert payload["time"].endswith("+00:00")


@pytest.mark.parametrize(("value", "expected"), [("text", "text"), ("JSON", "json"), ("Text", "text")])
def test_log_format_setting_accepts_any_case(value: str, expected: str) -> None:
    assert Settings(_env_file=None, log_format=value).log_format == expected


@pytest.mark.parametrize("overrides", [{"log_format": "xml"}, {"log_format": ""}, {"log_value_max_chars": 5}])
def test_bad_log_settings_are_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_text_is_the_default_format() -> None:
    assert Settings(_env_file=None).log_format == "text"
