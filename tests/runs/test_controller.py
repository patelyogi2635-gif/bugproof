import base64
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.runs.controller import (
    allowed_sources,
    can_transition,
    decode_cursor,
    encode_cursor,
    resolve_page_size,
)
from app.runs.model import RunStatus

EXPECTED_MOVES = {
    (RunStatus.QUEUED, RunStatus.RUNNING),
    (RunStatus.QUEUED, RunStatus.FAILED),
    (RunStatus.RUNNING, RunStatus.QUEUED),
    (RunStatus.RUNNING, RunStatus.DONE),
    (RunStatus.RUNNING, RunStatus.FAILED),
    (RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL),
    (RunStatus.AWAITING_APPROVAL, RunStatus.PUBLISHING),
    (RunStatus.AWAITING_APPROVAL, RunStatus.REJECTED),
    (RunStatus.PUBLISHING, RunStatus.PUBLISHED),
    (RunStatus.PUBLISHING, RunStatus.PUBLISH_FAILED),
    (RunStatus.PUBLISH_FAILED, RunStatus.PUBLISHING),
    (RunStatus.PUBLISH_FAILED, RunStatus.REJECTED),
}


@pytest.mark.parametrize("current", list(RunStatus))
@pytest.mark.parametrize("target", list(RunStatus))
def test_state_machine_allows_exactly_the_expected_moves(current: RunStatus, target: RunStatus) -> None:
    assert can_transition(current, target) == ((current, target) in EXPECTED_MOVES)


def test_allowed_sources() -> None:
    assert allowed_sources(RunStatus.RUNNING) == {RunStatus.QUEUED}
    assert allowed_sources(RunStatus.FAILED) == {RunStatus.QUEUED, RunStatus.RUNNING}
    assert allowed_sources(RunStatus.QUEUED) == {RunStatus.RUNNING}
    assert allowed_sources(RunStatus.DONE) == {RunStatus.RUNNING}


def test_cursor_round_trip_keeps_microseconds() -> None:
    created_at = datetime(2026, 12, 6, 10, 30, 15, 123456, tzinfo=UTC)
    run_id = uuid4()

    cursor = encode_cursor(created_at, run_id)

    assert "=" not in cursor
    assert decode_cursor(cursor) == (created_at, run_id)


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "not base64 !!",
        "a",
        b64(b"not json"),
        b64(b"[]"),
        b64(json.dumps({"c": "2026-12-06T10:00:00+00:00"}).encode()),
        b64(json.dumps({"c": "yesterday", "i": str(uuid4())}).encode()),
        b64(json.dumps({"c": "2026-12-06T10:00:00+00:00", "i": "not-a-uuid"}).encode()),
        b64(json.dumps({"c": "2026-12-06T10:00:00", "i": str(uuid4())}).encode()),
        b64(b"\xff\xfe"),
    ],
)
def test_malformed_cursor_is_a_validation_error(cursor: str) -> None:
    with pytest.raises(AppError) as caught:
        decode_cursor(cursor)
    assert caught.value.code == ErrorCode.VALIDATION_ERROR
    assert caught.value.details == {"field": "cursor"}


def test_page_size_default_and_bounds() -> None:
    settings = Settings(_env_file=None, runs_page_default=20, runs_page_max=50)
    assert resolve_page_size(None, settings) == 20
    assert resolve_page_size(1, settings) == 1
    assert resolve_page_size(50, settings) == 50
    for bad in (0, -1, 51):
        with pytest.raises(AppError) as caught:
            resolve_page_size(bad, settings)
        assert caught.value.code == ErrorCode.VALIDATION_ERROR


def test_default_page_size_never_exceeds_max() -> None:
    assert resolve_page_size(None, Settings(_env_file=None, runs_page_default=500, runs_page_max=100)) == 100
