import asyncio
import logging
import shutil
import threading
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.repomap.controller import map_repo
from app.repomap.model import RepoMap
from app.repomap.repository import get_cached_map
from app.repos.controller import run_git
from app.runs.model import EventType, RunEvent, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run, list_events, runs
from app.sandbox.model import BaselineStatus, SandboxReport, TestCaseResult, TestOutcome
from app.sandbox.repository import get_baseline
from app.worker.controller import claim_one, run_pipeline, run_worker
from app.worker.model import PipelineResult
from tests.scanners.fakes import empty_scan
from tests.worker.fakes import as_session

FIXTURE_REPO = Path(__file__).resolve().parents[1] / "repomap" / "fixtures" / "sample_repo"
REPO = "pallets/itsdangerous"
URL = "https://github.com/pallets/itsdangerous"
WORKER = "test-worker"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        workspace_root=tmp_path / "workspaces",
        worker_lease_s=1.5,
        worker_lease_safety_margin_s=0.3,
        worker_heartbeat_retry_s=0.05,
        worker_poll_interval_s=0.05,
        worker_sweep_interval_s=0.1,
        worker_retry_base_s=0.0,
        worker_max_jobs=4,
        worker_shutdown_grace_s=5.0,
    )


def make_sha(number: int) -> str:
    return f"{number:040x}"


async def create(engine: AsyncEngine, settings: Settings, number: int = 1) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), REPO, URL, "main", make_sha(number))


async def load(engine: AsyncEngine, settings: Settings, run_id: UUID) -> RunRecord:
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run_id)
    assert record is not None
    return record


async def events_of(engine: AsyncEngine, settings: Settings, run_id: UUID) -> list[RunEvent]:
    async with transaction(engine, settings) as conn:
        return await list_events(conn, run_id, 0, 500)


async def copy_fixture(run: RunRecord, workspace: Path, settings: Settings) -> None:
    await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
    await asyncio.to_thread(shutil.copytree, FIXTURE_REPO, workspace, dirs_exist_ok=True)
    marker = workspace / "pkg" / f"marker_{run.commit_sha[-8:]}.py"
    await asyncio.to_thread(marker.write_text, f"def run_{run.commit_sha[-8:]}():\n    return 1\n")


async def fake_sandbox(run: RunRecord, workspace: Path, settings: Settings) -> SandboxReport:
    assert (workspace / "pkg").is_dir()
    return SandboxReport(
        status=BaselineStatus.FAILED,
        python="3.13",
        image_id="sha256:fake",
        container=f"fake-{run.id}",
        total=2,
        passed=1,
        failed=1,
        tests=[
            TestCaseResult(nodeid="tests/test_a.py::test_ok", outcome=TestOutcome.PASSED),
            TestCaseResult(nodeid="tests/test_a.py::test_bad", outcome=TestOutcome.FAILED, message="assert 1 == 2"),
        ],
    )


def statuses_are(
    engine: AsyncEngine, settings: Settings, run_ids: list[UUID], wanted: set[RunStatus]
) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        for run_id in run_ids:
            if (await load(engine, settings, run_id)).status not in wanted:
                return False
        return True

    return check


async def wait_until(condition: Callable[[], Awaitable[bool]], limit_s: float = 15.0) -> None:
    deadline = time.monotonic() + limit_s
    while not await condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.05)


async def drive(
    engine: AsyncEngine, settings: Settings, pipeline: Callable, until: Callable[[], Awaitable[bool]]
) -> None:
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(engine, settings, stop, pipeline, WORKER))
    try:
        await wait_until(until)
        assert not worker.done()
    finally:
        stop.set()
        await worker


def attempt_folders(settings: Settings, run_id: UUID) -> list[Path]:
    run_dir = settings.workspace_root / str(run_id)
    return sorted(run_dir.iterdir()) if run_dir.exists() else []


async def test_queued_run_goes_to_done_with_its_map(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=copy_fixture)

    await drive(db_engine, settings, pipeline, statuses_are(db_engine, settings, [run.id], {RunStatus.DONE}))

    done = await load(db_engine, settings, run.id)
    assert (done.attempts, done.lease_token, done.error_code) == (1, None, None)
    assert done.map_schema_version == 1 and done.map_config_hash
    async with transaction(db_engine, settings) as conn:
        stored = await get_cached_map(conn, run.commit_sha, 1, done.map_config_hash)
    assert stored is not None and RepoMap.model_validate_json(stored).stats.parsed_files > 0
    history = await events_of(db_engine, settings, run.id)
    assert [event.seq for event in history] == list(range(1, len(history) + 1))
    assert [(event.type, event.data.get("step") or event.data.get("status")) for event in history] == [
        (EventType.STATUS_CHANGED, "running"),
        (EventType.STEP_STARTED, "clone"),
        (EventType.STEP_FINISHED, "clone"),
        (EventType.STEP_STARTED, "map"),
        (EventType.STEP_FINISHED, "map"),
        (EventType.STEP_STARTED, "baseline"),
        (EventType.STEP_FINISHED, "baseline"),
        (EventType.BASELINE_READY, "failed"),
        (EventType.STEP_STARTED, "scan"),
        (EventType.STEP_FINISHED, "scan"),
        (EventType.SCAN_READY, "ok"),
        (EventType.MAP_READY, None),
        (EventType.STATUS_CHANGED, "done"),
    ]
    async with transaction(db_engine, settings) as conn:
        baseline = await get_baseline(conn, run.id)
    assert baseline is not None and baseline.commit_sha == run.commit_sha
    assert (baseline.report.status, baseline.report.total, baseline.report.failed) == (BaselineStatus.FAILED, 2, 1)
    assert [case.outcome for case in baseline.report.tests] == [TestOutcome.PASSED, TestOutcome.FAILED]
    [folder] = attempt_folders(settings, run.id)
    assert folder.name.startswith("attempt-1-") and (folder / "repo" / "pkg").is_dir()


async def test_permanent_error_fails_and_removes_the_attempt_folder(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)

    async def broken_mapper(workspace: Path, settings: Settings) -> RepoMap:
        raise AppError(ErrorCode.REPO_MAP_FAILED, "Map failed")

    pipeline = partial(
        run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=copy_fixture, mapper=broken_mapper
    )
    await drive(db_engine, settings, pipeline, statuses_are(db_engine, settings, [run.id], {RunStatus.FAILED}))

    failed = await load(db_engine, settings, run.id)
    assert (failed.error_code, failed.error_message, failed.attempts) == ("repo_map_failed", "Map failed", 1)
    assert attempt_folders(settings, run.id) == []
    assert (await events_of(db_engine, settings, run.id))[-1].data == {
        "status": "failed",
        "error_code": "repo_map_failed",
    }


async def test_transient_error_is_retried_in_a_new_folder(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    calls = 0

    async def flaky_clone(run: RunRecord, workspace: Path, settings: Settings) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.to_thread(workspace.mkdir, parents=True)
            raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub hiccup")
        await copy_fixture(run, workspace, settings)

    pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=flaky_clone)
    await drive(db_engine, settings, pipeline, statuses_are(db_engine, settings, [run.id], {RunStatus.DONE}))

    assert (await load(db_engine, settings, run.id)).attempts == 2
    types = [event.type for event in await events_of(db_engine, settings, run.id)]
    assert EventType.RETRY_SCHEDULED in types
    names = [folder.name for folder in attempt_folders(settings, run.id)]
    assert len(names) == 2 and {name.split("-")[1] for name in names} == {"1", "2"}


async def test_transient_error_out_of_attempts_fails(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    limited = settings.model_copy(update={"worker_max_attempts": 2})

    async def always_down(run: RunRecord, workspace: Path, settings: Settings) -> None:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub down")

    pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=always_down)
    await drive(db_engine, limited, pipeline, statuses_are(db_engine, limited, [run.id], {RunStatus.FAILED}))

    failed = await load(db_engine, settings, run.id)
    assert (failed.attempts, failed.error_code) == (2, "upstream_failed")


async def test_second_run_of_the_same_commit_uses_the_cached_map(db_engine: AsyncEngine, settings: Settings) -> None:
    first = await create(db_engine, settings)
    second = await create(db_engine, settings)
    one_at_a_time = settings.model_copy(update={"worker_max_jobs": 1})
    calls = 0

    async def counting_mapper(workspace: Path, settings: Settings) -> RepoMap:
        nonlocal calls
        calls += 1
        return await map_repo(workspace, settings)

    pipeline = partial(
        run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=copy_fixture, mapper=counting_mapper
    )
    done = statuses_are(db_engine, settings, [first.id, second.id], {RunStatus.DONE})
    await drive(db_engine, one_at_a_time, pipeline, done)

    assert calls == 1
    cached_flags = []
    for run in (first, second):
        history = await events_of(db_engine, settings, run.id)
        [mapped] = [e for e in history if e.type == EventType.STEP_FINISHED and e.data["step"] == "map"]
        cached_flags.append(mapped.data["cached"])
    assert sorted(cached_flags) == [False, True]


async def test_ten_concurrent_runs_stay_isolated(db_engine: AsyncEngine, settings: Settings) -> None:
    created = [await create(db_engine, settings, number) for number in range(1, 11)]
    running = 0
    peak = 0

    async def slow_copy(run: RunRecord, workspace: Path, settings: Settings) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.1)
            await copy_fixture(run, workspace, settings)
        finally:
            running -= 1

    pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=slow_copy)
    ids = [run.id for run in created]
    await drive(db_engine, settings, pipeline, statuses_are(db_engine, settings, ids, {RunStatus.DONE}))

    assert 2 <= peak <= settings.worker_max_jobs
    folders = set()
    for run in created:
        record = await load(db_engine, settings, run.id)
        [folder] = attempt_folders(settings, run.id)
        folders.add(folder)
        markers = sorted(path.name for path in (folder / "repo" / "pkg").glob("marker_*.py"))
        assert markers == [f"marker_{run.commit_sha[-8:]}.py"]
        async with transaction(db_engine, settings) as conn:
            stored = await get_cached_map(conn, run.commit_sha, 1, record.map_config_hash)
        mapped = {outline.path for outline in RepoMap.model_validate_json(stored).files}
        assert {path for path in mapped if "marker_" in path} == {f"pkg/marker_{run.commit_sha[-8:]}.py"}
        history = await events_of(db_engine, settings, run.id)
        assert all(event.run_id == run.id for event in history)
        assert [event.seq for event in history] == list(range(1, len(history) + 1))
    assert len(folders) == 10


async def test_crashed_worker_run_is_recovered_by_another_worker(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    crashed = await claim_one(db_engine, settings, "crashed-worker")
    assert crashed is not None and crashed.id == run.id

    pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=copy_fixture)
    await drive(db_engine, settings, pipeline, statuses_are(db_engine, settings, [run.id], {RunStatus.DONE}))

    done = await load(db_engine, settings, run.id)
    assert done.attempts == 2
    types = [event.type for event in await events_of(db_engine, settings, run.id)]
    assert types.index(EventType.LEASE_EXPIRED) < types.index(EventType.RETRY_SCHEDULED)


async def test_crashed_worker_on_last_attempt_fails_as_worker_lost(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    single = settings.model_copy(update={"worker_max_attempts": 1})
    await claim_one(db_engine, single, "crashed-worker")

    pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=copy_fixture)
    await drive(db_engine, single, pipeline, statuses_are(db_engine, single, [run.id], {RunStatus.FAILED}))

    failed = await load(db_engine, settings, run.id)
    assert (failed.error_code, failed.attempts) == ("worker_lost", 1)


async def test_job_stops_and_writes_nothing_when_its_lease_is_taken(
    db_engine: AsyncEngine, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    run = await create(db_engine, settings)
    never = asyncio.Event()

    async def stuck(run: RunRecord, workspace: Path, engine: AsyncEngine, settings: Settings) -> PipelineResult:
        await never.wait()
        raise AssertionError

    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(db_engine, settings, stop, stuck, WORKER))
    try:
        await wait_until(statuses_are(db_engine, settings, [run.id], {RunStatus.RUNNING}))
        thief = uuid4()
        async with db_engine.begin() as conn:
            await conn.execute(update(runs).where(runs.c.id == run.id).values(lease_token=thief, lease_owner="thief"))
        seq_after_steal = (await load(db_engine, settings, run.id)).event_seq
        with caplog.at_level(logging.WARNING, logger="app.worker.controller"):

            async def lease_lost_logged() -> bool:
                return any(record.message == "lease_lost" for record in caplog.records)

            await wait_until(lease_lost_logged, limit_s=5)
    finally:
        stop.set()
        await worker

    after = await load(db_engine, settings, run.id)
    assert (after.status, after.lease_token, after.lease_owner) == (RunStatus.RUNNING, thief, "thief")
    assert after.event_seq == seq_after_steal


async def test_graceful_stop_lets_a_running_job_finish(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    started = asyncio.Event()

    async def short_job(run: RunRecord, workspace: Path, engine: AsyncEngine, settings: Settings) -> PipelineResult:
        started.set()
        await asyncio.sleep(0.5)
        return PipelineResult(map_schema_version=1, map_config_hash="fake")

    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(db_engine, settings, stop, short_job, WORKER))
    await asyncio.wait_for(started.wait(), 10)
    stop.set()
    await worker

    assert (await load(db_engine, settings, run.id)).status == RunStatus.DONE


async def test_short_grace_releases_the_run_without_using_an_attempt(
    db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await create(db_engine, settings)
    hasty = settings.model_copy(update={"worker_shutdown_grace_s": 0.1})
    started = asyncio.Event()

    async def endless(run: RunRecord, workspace: Path, engine: AsyncEngine, settings: Settings) -> PipelineResult:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError

    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(db_engine, hasty, stop, endless, WORKER))
    await asyncio.wait_for(started.wait(), 10)
    stop.set()
    await worker

    released = await load(db_engine, settings, run.id)
    assert (released.status, released.attempts, released.lease_token) == (RunStatus.QUEUED, 0, None)
    assert (await events_of(db_engine, settings, run.id))[-1].data == {"status": "queued", "reason": "worker_shutdown"}


def blocking_clone(release: threading.Event) -> Callable[[RunRecord, Path, Settings], Awaitable[None]]:
    async def clone(run: RunRecord, workspace: Path, settings: Settings) -> None:
        await asyncio.to_thread(workspace.mkdir, parents=True)

        def slow_git() -> None:
            release.wait(10)
            (workspace / "late.txt").write_text("written after the job was cancelled")

        await asyncio.to_thread(slow_git)

    return clone


async def test_cancelled_attempt_keeps_its_folder_while_the_retry_uses_its_own(
    db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await create(db_engine, settings)
    release = threading.Event()
    hasty = settings.model_copy(update={"worker_shutdown_grace_s": 0.1})
    try:
        stop = asyncio.Event()
        worker = asyncio.create_task(
            run_worker(
                db_engine,
                hasty,
                stop,
                partial(
                    run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=blocking_clone(release)
                ),
                WORKER,
            )
        )

        async def first_folder_made() -> bool:
            return len(attempt_folders(settings, run.id)) == 1

        await wait_until(first_folder_made)
        stop.set()
        await worker
        assert (await load(db_engine, settings, run.id)).status == RunStatus.QUEUED
        [first] = attempt_folders(settings, run.id)

        pipeline = partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=copy_fixture)
        await drive(db_engine, settings, pipeline, statuses_are(db_engine, settings, [run.id], {RunStatus.DONE}))

        folders = attempt_folders(settings, run.id)
        assert len(folders) == 2 and first in folders
        [second] = [folder for folder in folders if folder != first]
        assert not (first / "repo" / "late.txt").exists()
    finally:
        release.set()

    async def late_write_landed() -> bool:
        return (first / "repo" / "late.txt").exists()

    await wait_until(late_write_landed, limit_s=5)
    assert not (second / "repo" / "late.txt").exists()
    assert (second / "repo" / "pkg").is_dir()


async def test_job_timeout_fails_but_keeps_the_folder_for_the_running_thread(
    db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await create(db_engine, settings)
    release = threading.Event()
    quick = settings.model_copy(update={"clone_timeout_s": 0.1, "run_job_timeout_s": 0.3})
    try:
        pipeline = partial(
            run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=blocking_clone(release)
        )
        await drive(db_engine, quick, pipeline, statuses_are(db_engine, quick, [run.id], {RunStatus.FAILED}))
        failed = await load(db_engine, settings, run.id)
        assert failed.error_code == "run_timeout"
        [folder] = attempt_folders(settings, run.id)
    finally:
        release.set()

    async def late_write_landed() -> bool:
        return (folder / "repo" / "late.txt").exists()

    await wait_until(late_write_landed, limit_s=5)


async def test_shutdown_kills_the_git_tree_of_a_cancelled_job(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    hasty = settings.model_copy(update={"worker_shutdown_grace_s": 0.1})
    workspaces: list[Path] = []

    async def slow_git_clone(run: RunRecord, workspace: Path, settings: Settings) -> None:
        await asyncio.to_thread(workspace.mkdir, parents=True)
        workspaces.append(workspace)
        await run_git(["init", "--quiet"], workspace, settings)
        await run_git(["-c", "alias.slow=!sleep 3; echo late > late.txt", "slow"], workspace, settings)

    stop = asyncio.Event()
    worker = asyncio.create_task(
        run_worker(
            db_engine,
            hasty,
            stop,
            partial(run_pipeline, sandbox=as_session(fake_sandbox), scanner=empty_scan, clone=slow_git_clone),
            WORKER,
        )
    )

    async def git_running() -> bool:
        return bool(workspaces) and (workspaces[0] / ".git").is_dir()

    await wait_until(git_running)
    await asyncio.sleep(0.5)
    started = time.monotonic()
    stop.set()
    await worker

    assert time.monotonic() - started < 2.0
    assert (await load(db_engine, settings, run.id)).status == RunStatus.QUEUED
    await asyncio.sleep(3.5)
    assert not (workspaces[0] / "late.txt").exists()
