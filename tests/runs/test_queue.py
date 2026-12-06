import asyncio
from uuid import UUID, uuid4

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.runs.model import RunRecord, RunStatus
from app.runs.repository import (
    claim_next_run,
    complete_run,
    count_queued,
    extend_lease,
    fail_run,
    get_run,
    get_run_statuses,
    insert_run,
    lock_expired_runs,
    requeue_run,
    runs,
)

REPO = "pallets/itsdangerous"
URL = "https://github.com/pallets/itsdangerous"
LEASE_S = 60.0


def make_sha(number: int) -> str:
    return f"{number:040x}"


async def create(engine: AsyncEngine, settings: Settings, number: int = 1) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), REPO, URL, "main", make_sha(number))


async def claim(engine: AsyncEngine, settings: Settings, worker_id: str = "w1") -> RunRecord | None:
    async with transaction(engine, settings) as conn:
        return await claim_next_run(conn, worker_id, LEASE_S)


async def expire_lease(engine: AsyncEngine, run_id: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(runs).where(runs.c.id == run_id).values(lease_expires_at=text("now() - interval '1 second'"))
        )


async def load(engine: AsyncEngine, settings: Settings, run_id: UUID) -> RunRecord:
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run_id)
    assert record is not None
    return record


async def test_claim_leases_the_run_and_counts_an_attempt(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    claimed = await claim(db_engine, settings, "host:1:abc")
    assert claimed is not None and claimed.id == run.id
    assert claimed.status == RunStatus.RUNNING
    assert claimed.attempts == 1
    assert claimed.lease_token is not None and claimed.lease_owner == "host:1:abc"
    assert claimed.lease_expires_at is not None and claimed.lease_expires_at > claimed.updated_at
    assert await claim(db_engine, settings) is None


async def test_empty_queue_claims_nothing(db_engine: AsyncEngine, settings: Settings) -> None:
    assert await claim(db_engine, settings) is None


async def test_oldest_due_run_is_claimed_first(db_engine: AsyncEngine, settings: Settings) -> None:
    first = await create(db_engine, settings, 1)
    second = await create(db_engine, settings, 2)
    assert (await claim(db_engine, settings)).id == first.id
    assert (await claim(db_engine, settings)).id == second.id


async def test_run_due_in_the_future_is_not_claimable(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    claimed = await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        await requeue_run(conn, run.id, claimed.lease_token, 3600, count_attempt=True)
    assert await claim(db_engine, settings) is None


async def test_twenty_concurrent_claims_on_one_run_have_one_winner(db_engine: AsyncEngine, settings: Settings) -> None:
    await create(db_engine, settings)
    results = await asyncio.gather(*(claim(db_engine, settings, f"w{i}") for i in range(20)))
    assert sum(result is not None for result in results) == 1


async def test_concurrent_claimers_take_each_run_exactly_once(db_engine: AsyncEngine, settings: Settings) -> None:
    created = {(await create(db_engine, settings, number)).id for number in range(10)}

    async def drain(worker_id: str) -> list[UUID]:
        taken = []
        while (record := await claim(db_engine, settings, worker_id)) is not None:
            taken.append(record.id)
        return taken

    batches = await asyncio.gather(*(drain(f"w{i}") for i in range(5)))
    claimed = [run_id for batch in batches for run_id in batch]
    assert sorted(claimed) == sorted(created)


async def test_heartbeat_extends_only_our_lease(db_engine: AsyncEngine, settings: Settings) -> None:
    await create(db_engine, settings)
    claimed = await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        renewed = await extend_lease(conn, claimed.id, claimed.lease_token, LEASE_S * 2)
        stranger = await extend_lease(conn, claimed.id, uuid4(), LEASE_S)
    assert renewed is not None and renewed > claimed.lease_expires_at
    assert stranger is None


async def test_old_owner_is_fenced_out_after_its_lease_is_taken(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    old = await claim(db_engine, settings, "old")
    await expire_lease(db_engine, run.id)
    async with transaction(db_engine, settings) as conn:
        [expired] = await lock_expired_runs(conn, 10)
        await requeue_run(conn, expired.id, expired.lease_token, 0, count_attempt=True)
    new = await claim(db_engine, settings, "new")
    assert new is not None and new.lease_token != old.lease_token and new.attempts == 2

    async with transaction(db_engine, settings) as conn:
        assert await extend_lease(conn, run.id, old.lease_token, LEASE_S) is None
        assert await complete_run(conn, run.id, old.lease_token, 1, "h") is None
        assert await fail_run(conn, run.id, old.lease_token, "x", "x") is None
        assert await requeue_run(conn, run.id, old.lease_token, 0, count_attempt=True) is None

    current = await load(db_engine, settings, run.id)
    assert (current.status, current.lease_owner, current.lease_token) == (RunStatus.RUNNING, "new", new.lease_token)


async def test_complete_stores_map_key_and_clears_lease(db_engine: AsyncEngine, settings: Settings) -> None:
    await create(db_engine, settings)
    claimed = await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        done = await complete_run(conn, claimed.id, claimed.lease_token, 1, "abc123")
    assert done.status == RunStatus.DONE and done.finished_at is not None
    assert (done.map_schema_version, done.map_config_hash) == (1, "abc123")
    assert (done.lease_token, done.lease_owner, done.lease_expires_at) == (None, None, None)


async def test_fail_stores_error_and_clears_lease(db_engine: AsyncEngine, settings: Settings) -> None:
    await create(db_engine, settings)
    claimed = await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        failed = await fail_run(conn, claimed.id, claimed.lease_token, "clone_failed", "Clone failed")
    assert (failed.status, failed.error_code, failed.error_message) == (
        RunStatus.FAILED,
        "clone_failed",
        "Clone failed",
    )
    assert failed.lease_token is None and failed.finished_at is not None


async def test_requeue_after_shutdown_does_not_use_up_an_attempt(db_engine: AsyncEngine, settings: Settings) -> None:
    await create(db_engine, settings)
    claimed = await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        released = await requeue_run(conn, claimed.id, claimed.lease_token, 0, count_attempt=False)
    assert (released.status, released.attempts, released.lease_token) == (RunStatus.QUEUED, 0, None)
    again = await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        retried = await requeue_run(conn, again.id, again.lease_token, 0, count_attempt=True)
    assert retried.attempts == 1


async def test_lock_expired_runs_ignores_live_leases(db_engine: AsyncEngine, settings: Settings) -> None:
    live = await create(db_engine, settings, 1)
    dead = await create(db_engine, settings, 2)
    await claim(db_engine, settings)
    await claim(db_engine, settings)
    await expire_lease(db_engine, dead.id)
    async with transaction(db_engine, settings) as conn:
        expired = await lock_expired_runs(conn, 10)
    assert [record.id for record in expired] == [dead.id]
    assert live.id != dead.id


async def test_concurrent_sweepers_never_take_the_same_row(db_engine: AsyncEngine, settings: Settings) -> None:
    created = [await create(db_engine, settings, number) for number in range(6)]
    for record in created:
        await claim(db_engine, settings)
        await expire_lease(db_engine, record.id)
    gate = asyncio.Barrier(3)

    async def sweep() -> list[UUID]:
        async with transaction(db_engine, settings) as conn:
            locked = await lock_expired_runs(conn, 2)
            await gate.wait()
            for record in locked:
                await requeue_run(conn, record.id, record.lease_token, 0, count_attempt=True)
            return [record.id for record in locked]

    batches = await asyncio.gather(*(sweep() for _ in range(3)))
    swept = [run_id for batch in batches for run_id in batch]
    assert sorted(swept) == sorted(record.id for record in created)


async def test_count_queued_and_batch_status_lookup(db_engine: AsyncEngine, settings: Settings) -> None:
    first = await create(db_engine, settings, 1)
    second = await create(db_engine, settings, 2)
    await claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        assert await count_queued(conn) == 1
        found = await get_run_statuses(conn, [first.id, second.id, uuid4()])
        assert await get_run_statuses(conn, []) == {}
    assert {run_id: record.status for run_id, record in found.items()} == {
        first.id: RunStatus.RUNNING,
        second.id: RunStatus.QUEUED,
    }
