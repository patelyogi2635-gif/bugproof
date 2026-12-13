import asyncio
import io
import json
import logging
import sys
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.core.config import Settings
from app.core.logging import build_log_payload, get_request_id, setup_logging
from app.core.middleware import choose_request_id

HEX_ID_LENGTH = 32


@pytest.fixture
def log_stream(app: FastAPI) -> Iterator[io.StringIO]:
    stream = io.StringIO()
    setup_logging(Settings(_env_file=None, log_format="json"), stream)
    yield stream
    setup_logging(Settings(_env_file=None))


def read_log_lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def find_lines(lines: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
    return [line for line in lines if line["message"] == message]


def make_record(
    message: str = "cloned %s", args: tuple[Any, ...] = ("a/b",), exc_info: Any = None
) -> logging.LogRecord:
    return logging.LogRecord("bugproof.test", logging.INFO, __file__, 1, message, args, exc_info)


def test_payload_has_core_fields_context_and_extras() -> None:
    record = make_record()
    record.repo = "a/b"

    payload = build_log_payload(record, "req-1", "run-1")

    assert payload["message"] == "cloned a/b"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "bugproof.test"
    assert payload["request_id"] == "req-1"
    assert payload["run_id"] == "run-1"
    assert payload["repo"] == "a/b"
    assert payload["time"].endswith("+00:00")
    assert "exception" not in payload


def test_extras_cannot_override_core_fields() -> None:
    record = make_record()
    record.level = "FAKE"
    record.request_id = "spoofed"

    payload = build_log_payload(record, "req-1", None)

    assert payload["level"] == "INFO"
    assert payload["request_id"] == "req-1"


def test_payload_includes_exception_traceback() -> None:
    try:
        raise ValueError("bad value")
    except ValueError:
        record = make_record("failed", (), sys.exc_info())

    payload = build_log_payload(record, None, None)

    assert "ValueError: bad value" in payload["exception"]


@pytest.mark.parametrize(
    ("incoming", "reused"),
    [
        ("abc-123", True),
        ("trace.id_42", True),
        ("a" * 128, True),
        ("a" * 129, False),
        ("bad id", False),
        ("line\nbreak", False),
        ("", False),
        (None, False),
    ],
)
def test_choose_request_id_reuses_only_safe_values(incoming: str | None, reused: bool) -> None:
    request_id = choose_request_id(incoming, max_length=128)

    if reused:
        assert request_id == incoming
    else:
        assert len(request_id) == HEX_ID_LENGTH
        assert request_id != incoming


async def test_access_log_line_carries_incoming_request_id(client: AsyncClient, log_stream: io.StringIO) -> None:
    response = await client.get("/health", headers={"X-Request-ID": "client-id-1"})

    assert response.headers["x-request-id"] == "client-id-1"
    [line] = find_lines(read_log_lines(log_stream), "request_completed")
    assert line["request_id"] == "client-id-1"
    assert line["method"] == "GET"
    assert line["path"] == "/health"
    assert line["status"] == 200
    assert isinstance(line["duration_ms"], float)


async def test_generated_request_id_matches_header_and_log(client: AsyncClient, log_stream: io.StringIO) -> None:
    response = await client.get("/health")

    request_id = response.headers["x-request-id"]
    assert len(request_id) == HEX_ID_LENGTH
    [line] = find_lines(read_log_lines(log_stream), "request_completed")
    assert line["request_id"] == request_id


async def test_unhandled_error_is_logged_with_request_id_and_traceback(
    client: AsyncClient, log_stream: io.StringIO
) -> None:
    response = await client.get("/_test/boom", headers={"X-Request-ID": "boom-1"})

    lines = read_log_lines(log_stream)
    [error_line] = find_lines(lines, "unhandled_error")
    assert error_line["level"] == "ERROR"
    assert error_line["request_id"] == "boom-1"
    assert "RuntimeError" in error_line["exception"]
    [access_line] = find_lines(lines, "request_completed")
    assert access_line["status"] == 500
    assert response.headers["x-request-id"] == "boom-1"


async def test_every_app_line_during_a_request_carries_its_request_id(
    client: AsyncClient, log_stream: io.StringIO
) -> None:
    await client.get("/_test/app-error", headers={"X-Request-ID": "json-1"})

    app_lines = [line for line in read_log_lines(log_stream) if line["logger"].startswith("app.")]
    assert {line["message"] for line in app_lines} == {"app_error", "request_completed"}
    assert all(line["request_id"] == "json-1" for line in app_lines)


async def test_concurrent_requests_keep_their_own_request_id(client: AsyncClient) -> None:
    request_ids = [f"req-{index}" for index in range(25)]

    responses = await asyncio.gather(
        *(client.get("/_test/request-id", headers={"X-Request-ID": request_id}) for request_id in request_ids)
    )

    for request_id, response in zip(request_ids, responses, strict=True):
        assert response.json() == {"request_id": request_id}
        assert response.headers["x-request-id"] == request_id


async def test_request_id_reaches_worker_threads(client: AsyncClient) -> None:
    response = await client.get("/_test/thread-request-id", headers={"X-Request-ID": "thread-1"})

    assert response.json() == {"request_id": "thread-1"}


async def test_request_id_is_cleared_after_the_request(client: AsyncClient) -> None:
    await client.get("/health", headers={"X-Request-ID": "short-lived"})

    assert get_request_id() is None
