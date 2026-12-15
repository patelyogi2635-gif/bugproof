import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import build_engine, transaction
from app.core.errors import AppError, ErrorCode
from app.main import lifespan
from app.runs.controller import (
    format_sse_error,
    format_sse_event,
    get_run_or_404,
    resolve_start_seq,
    stream_run_events,
)
from app.runs.model import EventType, RunEvent, RunRecord, RunStatus
from app.runs.repository import append_event, claim_next_run, insert_run, transition_status
from tests.auth.helpers import act_as_admin
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import build_settings

REPO = "pallets/itsdangerous"
URL = "https://github.com/pallets/itsdangerous"


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(
        tmp_path,
        database_url=migrated_database_url,
        sse_poll_interval_s=0.05,
        sse_keepalive_s=60.0,
        sse_batch_size=3,
    )


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def connected() -> bool:
    return False


async def create_run(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        run = await insert_run(conn, uuid4(), REPO, URL, "main", "c" * 40)
        await append_event(conn, run.id, EventType.RUN_CREATED, {"commit_sha": "c" * 40})
    return run


async def start_run(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        run = await claim_next_run(conn, "w", 60)
        await append_event(conn, run.id, EventType.STATUS_CHANGED, {"status": "running"})
    return run


async def add_steps(engine: AsyncEngine, settings: Settings, run_id: UUID, count: int) -> None:
    for number in range(count):
        async with transaction(engine, settings) as conn:
            await append_event(conn, run_id, EventType.STEP_STARTED, {"step": f"s{number}"})


async def finish(engine: AsyncEngine, settings: Settings, run_id: UUID) -> None:
    async with transaction(engine, settings) as conn:
        await transition_status(conn, run_id, RunStatus.DONE, frozenset({RunStatus.RUNNING}))
        await append_event(conn, run_id, EventType.STATUS_CHANGED, {"status": "done"})


async def finished_run(engine: AsyncEngine, settings: Settings, steps: int = 5) -> RunRecord:
    run = await create_run(engine, settings)
    await start_run(engine, settings)
    await add_steps(engine, settings, run.id, steps)
    await finish(engine, settings, run.id)
    return run


def parse_frames(text: str) -> list[dict[str, str]]:
    frames = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        fields: dict[str, str] = {}
        for line in block.split("\n"):
            key, _, value = line.partition(": ") if not line.startswith(":") else ("comment", "", line[2:])
            fields[key] = value
        frames.append(fields)
    return frames


def event_ids(frames: list[dict[str, str]]) -> list[int]:
    return [int(frame["id"]) for frame in frames if "id" in frame]


async def collect(engine: AsyncEngine, settings: Settings, run_id: UUID, after: int = 0) -> list[dict[str, str]]:
    chunks = [
        chunk async for chunk in stream_run_events(engine, run_id, after, settings, connected, open_streams=set())
    ]
    return parse_frames("".join(chunks))


@pytest.mark.parametrize(
    ("header", "after", "expected"),
    [(None, None, 0), (None, 4, 4), ("7", None, 7), ("7", 2, 7), (" 12 ", None, 12), ("0", None, 0)],
)
def test_resolve_start_seq(header: str | None, after: int | None, expected: int) -> None:
    assert resolve_start_seq(header, after) == expected


@pytest.mark.parametrize("header", ["", "-1", "abc", "1.5", "12345678901", "٣"])
def test_bad_last_event_id_is_rejected(header: str) -> None:
    with pytest.raises(AppError) as error:
        resolve_start_seq(header, None)
    assert error.value.details == {"field": "Last-Event-ID"}


def test_format_sse_event_is_one_frame() -> None:
    event = RunEvent(
        run_id=uuid4(),
        seq=3,
        type=EventType.STEP_STARTED,
        data={"step": "clone\nx"},
        created_at=datetime(2026, 12, 6, tzinfo=UTC),
    )
    frame = format_sse_event(event)
    assert frame.endswith("\n\n") and frame.count("\n") == 4
    [parsed] = parse_frames(frame)
    assert (parsed["id"], parsed["event"]) == ("3", "step_started")
    assert json.loads(parsed["data"])["data"] == {"step": "clone\nx"}


def test_format_sse_error_has_no_id() -> None:
    [parsed] = parse_frames(format_sse_error(AppError(ErrorCode.DB_UNAVAILABLE, "Database unavailable")))
    assert "id" not in parsed and parsed["event"] == "error"
    assert json.loads(parsed["data"])["code"] == "db_unavailable"


async def test_finished_run_streams_every_event_then_ends(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await finished_run(db_engine, settings, steps=5)
    frames = await collect(db_engine, settings, run.id)
    assert frames[0] == {"retry": str(settings.sse_retry_ms)}
    assert event_ids(frames) == list(range(1, 9))
    assert frames[-1]["event"] == "status_changed"


async def test_replay_sends_exactly_the_events_after_the_given_id(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await finished_run(db_engine, settings, steps=5)
    assert event_ids(await collect(db_engine, settings, run.id, after=5)) == [6, 7, 8]
    assert event_ids(await collect(db_engine, settings, run.id, after=8)) == []


async def test_live_events_arrive_and_the_stream_ends_when_the_run_finishes(
    db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await create_run(db_engine, settings)
    await start_run(db_engine, settings)
    collector = asyncio.create_task(collect(db_engine, settings, run.id))
    await asyncio.sleep(0.2)
    assert not collector.done()
    await add_steps(db_engine, settings, run.id, 4)
    await finish(db_engine, settings, run.id)
    frames = await asyncio.wait_for(collector, 5)
    assert event_ids(frames) == list(range(1, 8))


async def test_idle_stream_sends_keepalive_pings(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create_run(db_engine, settings)
    chatty = settings.model_copy(update={"sse_keepalive_s": 0.1})
    chunks = []
    async for chunk in stream_run_events(db_engine, run.id, 0, chatty, connected, set()):
        chunks.append(chunk)
        if chunks.count(": ping\n\n") == 2:
            break
    assert chunks.count(": ping\n\n") == 2


async def test_stream_stops_when_the_client_disconnects(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create_run(db_engine, settings)
    gone = asyncio.Event()

    async def disconnected() -> bool:
        return gone.is_set()

    open_streams: set[object] = set()
    chunks = []

    async def consume() -> None:
        async for chunk in stream_run_events(db_engine, run.id, 0, settings, disconnected, open_streams):
            chunks.append(chunk)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.2)
    assert len(open_streams) == 1
    gone.set()
    await asyncio.wait_for(consumer, 5)
    assert open_streams == set()
    assert event_ids(parse_frames("".join(chunks))) == [1]


async def test_stream_ends_after_its_maximum_duration(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create_run(db_engine, settings)
    brief = settings.model_copy(update={"sse_max_stream_s": 0.2})
    frames = await asyncio.wait_for(collect(db_engine, brief, run.id), 5)
    assert event_ids(frames) == [1]


async def test_database_failure_ends_the_stream_with_an_error_frame(settings: Settings) -> None:
    unreachable = settings.model_copy(update={"db_connect_timeout_s": 0.5})
    engine = build_engine(unreachable, url="postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none_test")
    try:
        frames = await asyncio.wait_for(collect(engine, unreachable, uuid4()), 10)
    finally:
        await engine.dispose()
    assert frames[-1]["event"] == "error"
    assert json.loads(frames[-1]["data"])["code"] == "db_unavailable"


async def test_open_streams_hold_no_connection_between_polls(
    migrated_database_url: str, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await create_run(db_engine, settings)
    await start_run(db_engine, settings)
    tight = settings.model_copy(
        update={"db_pool_size": 1, "db_max_overflow": 0, "db_pool_timeout_s": 0.5, "sse_poll_interval_s": 0.2}
    )
    engine = build_engine(tight, url=migrated_database_url)
    gone = asyncio.Event()

    async def disconnected() -> bool:
        return gone.is_set()

    async def consume() -> None:
        async for _ in stream_run_events(engine, run.id, 0, tight, disconnected, set()):
            pass

    try:
        streams = [asyncio.create_task(consume()) for _ in range(3)]
        await asyncio.sleep(0.3)
        for _ in range(5):
            assert (await get_run_or_404(engine, run.id, tight)).status == RunStatus.RUNNING
            await asyncio.sleep(0.1)
        gone.set()
        await asyncio.wait_for(asyncio.gather(*streams), 5)
    finally:
        await engine.dispose()


async def test_events_endpoint_streams_a_finished_run(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await finished_run(db_engine, settings, steps=2)

    response = await api.get(f"/runs/{run.id}/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert event_ids(parse_frames(response.text)) == [1, 2, 3, 4, 5]


async def test_events_endpoint_replays_after_last_event_id(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await finished_run(db_engine, settings, steps=2)

    by_header = await api.get(f"/runs/{run.id}/events", headers={"Last-Event-ID": "3"})
    by_query = await api.get(f"/runs/{run.id}/events", params={"after": 4})

    assert event_ids(parse_frames(by_header.text)) == [4, 5]
    assert event_ids(parse_frames(by_query.text)) == [5]


async def test_events_endpoint_rejects_bad_input_and_unknown_runs(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await finished_run(db_engine, settings, steps=1)

    assert_error_shape(await api.get(f"/runs/{run.id}/events", headers={"Last-Event-ID": "x"}), 422, "validation_error")
    assert_error_shape(await api.get(f"/runs/{run.id}/events", params={"after": -1}), 422, "validation_error")
    assert_error_shape(await api.get(f"/runs/{uuid4()}/events"), 404, "run_not_found")


async def test_events_endpoint_refuses_streams_over_the_cap(
    app: FastAPI, api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await finished_run(db_engine, settings, steps=1)
    app.state.sse_streams.update(object() for _ in range(settings.sse_max_streams))

    response = await api.get(f"/runs/{run.id}/events")

    error = assert_error_shape(response, 503, "server_busy")
    assert response.headers["retry-after"] == str(error["details"]["retry_after_s"])
