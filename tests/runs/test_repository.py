import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.repository import upsert_user
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.runs.model import ALLOWED_TRANSITIONS, EventType, RunRecord, RunStatus
from app.runs.repository import (
    append_event,
    claim_next_run,
    events,
    find_reusable_run,
    get_run,
    insert_run,
    list_events,
    list_runs_page,
    lock_run_key,
    run_lock_key,
    runs,
    transition_status,
)

REPO = "pallets/itsdangerous"
URL = "https://github.com/pallets/itsdangerous"
WINDOW_S = 600


def make_sha(number: int) -> str:
    return f"{number:040x}"


async def owner(engine: AsyncEngine, settings: Settings, github_id: int = 1) -> UUID:
    async with transaction(engine, settings) as conn:
        return (await upsert_user(conn, github_id, f"user{github_id}")).id


async def create(engine: AsyncEngine, settings: Settings, sha: str = make_sha(1), repo: str = REPO) -> RunRecord:
    owner_id = await owner(engine, settings)
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), repo, URL, "main", sha, owner_id)


async def move(
    engine: AsyncEngine, settings: Settings, run_id: UUID, to: RunStatus, *froms: RunStatus
) -> RunRecord | None:
    async with transaction(engine, settings) as conn:
        return await transition_status(conn, run_id, to, frozenset(froms))


async def create_or_reuse(engine: AsyncEngine, settings: Settings, sha: str, owner_id: UUID) -> tuple[RunRecord, bool]:
    async with transaction(engine, settings) as conn:
        await lock_run_key(conn, run_lock_key(owner_id))
        existing = await find_reusable_run(conn, owner_id, REPO, sha, WINDOW_S)
        if existing is not None:
            return existing, False
        return await insert_run(conn, uuid4(), REPO, URL, "main", sha, owner_id), True


async def count_runs(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(runs))).scalar_one()


def test_run_lock_key_is_per_user() -> None:
    first, second = uuid4(), uuid4()

    assert run_lock_key(first) == run_lock_key(first)
    assert run_lock_key(first) != run_lock_key(second)


async def test_insert_and_get_run(db_engine: AsyncEngine, settings: Settings) -> None:
    created = await create(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        loaded = await get_run(conn, created.id)
    assert loaded == created
    assert created.status == RunStatus.QUEUED
    assert created.event_seq == 0
    assert created.created_at.tzinfo is not None
    assert created.started_at is None and created.finished_at is None


async def test_get_unknown_run_returns_none(db_engine: AsyncEngine, settings: Settings) -> None:
    async with transaction(db_engine, settings) as conn:
        assert await get_run(conn, uuid4()) is None


async def test_duplicate_run_id_is_rejected(db_engine: AsyncEngine, settings: Settings) -> None:
    created = await create(db_engine, settings)
    with pytest.raises(IntegrityError):
        async with transaction(db_engine, settings) as conn:
            await insert_run(conn, created.id, REPO, URL, "main", make_sha(2))


async def claim(engine: AsyncEngine, settings: Settings, worker_id: str = "w1") -> RunRecord | None:
    async with transaction(engine, settings) as conn:
        return await claim_next_run(conn, worker_id, 60)


async def test_transition_path_sets_timestamps(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    running = await claim(db_engine, settings)
    assert running is not None and running.id == run.id and running.status == RunStatus.RUNNING
    assert running.started_at is not None and running.finished_at is None
    done = await move(db_engine, settings, run.id, RunStatus.DONE, RunStatus.RUNNING)
    assert done is not None and done.finished_at is not None
    assert (done.lease_token, done.lease_owner, done.lease_expires_at) == (None, None, None)


async def test_generic_transition_never_starts_a_run(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    with pytest.raises(ValueError, match="claim_next_run"):
        await move(db_engine, settings, run.id, RunStatus.RUNNING, RunStatus.QUEUED)


async def test_failed_transition_stores_error(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        failed = await transition_status(
            conn, run.id, RunStatus.FAILED, frozenset({RunStatus.QUEUED}), "clone_failed", "Clone failed"
        )
    assert failed is not None
    assert (failed.status, failed.error_code, failed.error_message) == (
        RunStatus.FAILED,
        "clone_failed",
        "Clone failed",
    )


async def test_transition_from_wrong_state_changes_nothing(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    assert await move(db_engine, settings, run.id, RunStatus.DONE, RunStatus.RUNNING) is None
    async with transaction(db_engine, settings) as conn:
        assert (await get_run(conn, run.id)).status == RunStatus.QUEUED


async def test_transition_of_unknown_run_returns_none(db_engine: AsyncEngine, settings: Settings) -> None:
    assert await move(db_engine, settings, uuid4(), RunStatus.FAILED, RunStatus.QUEUED) is None


async def test_concurrent_finish_has_exactly_one_winner(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    await claim(db_engine, settings)
    froms = tuple(status for status, targets in ALLOWED_TRANSITIONS.items() if RunStatus.DONE in targets)
    results = await asyncio.gather(*(move(db_engine, settings, run.id, RunStatus.DONE, *froms) for _ in range(5)))
    assert sum(result is not None for result in results) == 1


async def test_events_get_gap_free_sequence_numbers(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    for _ in range(3):
        async with transaction(db_engine, settings) as conn:
            await append_event(conn, run.id, EventType.STATUS_CHANGED, {"to": "running"})
    async with transaction(db_engine, settings) as conn:
        stored = await list_events(conn, run.id, after_seq=0, limit=10)
        after_first = await list_events(conn, run.id, after_seq=1, limit=10)
        loaded = await get_run(conn, run.id)
    assert [event.seq for event in stored] == [1, 2, 3]
    assert [event.seq for event in after_first] == [2, 3]
    assert stored[0].data == {"to": "running"}
    assert loaded.event_seq == 3


async def test_concurrent_events_never_share_or_skip_a_number(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)

    async def add() -> int:
        async with transaction(db_engine, settings) as conn:
            return (await append_event(conn, run.id, EventType.STATUS_CHANGED)).seq

    seqs = await asyncio.gather(*(add() for _ in range(50)))
    assert sorted(seqs) == list(range(1, 51))


async def test_event_for_unknown_run_raises_run_not_found(db_engine: AsyncEngine, settings: Settings) -> None:
    with pytest.raises(AppError) as caught:
        async with transaction(db_engine, settings) as conn:
            await append_event(conn, uuid4(), EventType.RUN_CREATED)
    assert caught.value.code == ErrorCode.RUN_NOT_FOUND


async def test_rolled_back_event_does_not_consume_a_number(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    with pytest.raises(AppError):
        async with transaction(db_engine, settings) as conn:
            await append_event(conn, run.id, EventType.STATUS_CHANGED)
            raise AppError(ErrorCode.INTERNAL_ERROR, "boom")
    async with transaction(db_engine, settings) as conn:
        event = await append_event(conn, run.id, EventType.STATUS_CHANGED)
    assert event.seq == 1


async def test_deleting_a_run_deletes_its_events(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        await append_event(conn, run.id, EventType.RUN_CREATED)
        await conn.execute(delete(runs).where(runs.c.id == run.id))
        remaining = (await conn.execute(select(func.count()).select_from(events))).scalar_one()
    assert remaining == 0


async def test_reusable_run_found_within_window(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    run_owner = run.owner_id
    stranger = await owner(db_engine, settings, github_id=2)
    async with transaction(db_engine, settings) as conn:
        assert await find_reusable_run(conn, run_owner, REPO, run.commit_sha, WINDOW_S) == run
        assert await find_reusable_run(conn, run_owner, REPO, make_sha(2), WINDOW_S) is None
        assert await find_reusable_run(conn, run_owner, "other/repo", run.commit_sha, WINDOW_S) is None
        assert await find_reusable_run(conn, run_owner, REPO, run.commit_sha, 0) is None
        assert await find_reusable_run(conn, stranger, REPO, run.commit_sha, WINDOW_S) is None


async def test_done_run_is_reused_but_failed_run_is_not(db_engine: AsyncEngine, settings: Settings) -> None:
    done = await create(db_engine, settings, make_sha(1))
    run_owner = done.owner_id
    await claim(db_engine, settings)
    await move(db_engine, settings, done.id, RunStatus.DONE, RunStatus.RUNNING)
    failed = await create(db_engine, settings, make_sha(2))
    await move(db_engine, settings, failed.id, RunStatus.FAILED, RunStatus.QUEUED)
    async with transaction(db_engine, settings) as conn:
        assert (await find_reusable_run(conn, run_owner, REPO, make_sha(1), WINDOW_S)).id == done.id
        assert await find_reusable_run(conn, run_owner, REPO, make_sha(2), WINDOW_S) is None


async def test_run_outside_window_is_not_reused(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    run_owner = run.owner_id
    async with transaction(db_engine, settings) as conn:
        await conn.execute(
            runs.update().where(runs.c.id == run.id).values(created_at=func.now() - func.make_interval(0, 0, 0, 0, 1))
        )
        assert await find_reusable_run(conn, run_owner, REPO, run.commit_sha, WINDOW_S) is None


async def test_concurrent_creates_for_same_commit_make_one_run(db_engine: AsyncEngine, settings: Settings) -> None:
    user_id = await owner(db_engine, settings)
    results = await asyncio.gather(*(create_or_reuse(db_engine, settings, make_sha(7), user_id) for _ in range(10)))
    assert sum(created for _, created in results) == 1
    assert len({run.id for run, _ in results}) == 1
    assert await count_runs(db_engine) == 1


async def test_concurrent_creates_for_different_commits_do_not_block(
    db_engine: AsyncEngine, settings: Settings
) -> None:
    user_id = await owner(db_engine, settings)
    results = await asyncio.gather(*(create_or_reuse(db_engine, settings, make_sha(n), user_id) for n in range(10)))
    assert all(created for _, created in results)
    assert await count_runs(db_engine) == 10


async def page_through(
    engine: AsyncEngine, settings: Settings, size: int, status: RunStatus | None = None
) -> list[list[RunRecord]]:
    pages: list[list[RunRecord]] = []
    after = None
    while True:
        async with transaction(engine, settings) as conn:
            rows = await list_runs_page(conn, size + 1, after, status)
        pages.append(rows[:size])
        if len(rows) <= size:
            return pages
        last = rows[size - 1]
        after = (last.created_at, last.id)


async def test_keyset_pages_have_no_duplicates_or_gaps(db_engine: AsyncEngine, settings: Settings) -> None:
    for number in range(20):
        await create(db_engine, settings, make_sha(number))
    async with transaction(db_engine, settings) as conn:
        for number in range(20, 25):
            await insert_run(conn, uuid4(), REPO, URL, "main", make_sha(number))
    pages = await page_through(db_engine, settings, 10)
    flat = [run for page in pages for run in page]
    assert [len(page) for page in pages] == [10, 10, 5]
    assert len({run.id for run in flat}) == 25
    keys = [(run.created_at, run.id) for run in flat]
    assert keys == sorted(keys, reverse=True)


async def test_new_runs_do_not_shift_later_pages(db_engine: AsyncEngine, settings: Settings) -> None:
    for number in range(6):
        await create(db_engine, settings, make_sha(number))
    async with transaction(db_engine, settings) as conn:
        first = await list_runs_page(conn, 3)
    await create(db_engine, settings, make_sha(99))
    async with transaction(db_engine, settings) as conn:
        second = await list_runs_page(conn, 3, (first[-1].created_at, first[-1].id))
    assert {run.id for run in first}.isdisjoint({run.id for run in second})
    assert len(second) == 3


async def test_list_filters_by_status(db_engine: AsyncEngine, settings: Settings) -> None:
    runs_created = [await create(db_engine, settings, make_sha(number)) for number in range(4)]
    await move(db_engine, settings, runs_created[0].id, RunStatus.FAILED, RunStatus.QUEUED)
    pages = await page_through(db_engine, settings, 10, RunStatus.FAILED)
    assert [run.id for run in pages[0]] == [runs_created[0].id]
