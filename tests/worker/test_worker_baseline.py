import asyncio
import shutil
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.runs.model import EventType, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run, list_events
from app.sandbox.model import BaselineStatus, SandboxReport, StoredBaseline, TestCaseResult, TestOutcome
from app.sandbox.repository import get_baseline, upsert_baseline
from app.worker.controller import claim_one, finish_job, run_pipeline, run_worker
from app.worker.model import JobOutcome, OutcomeKind, PipelineResult
from tests.scanners.fakes import empty_scan

FIXTURE_REPO = Path(__file__).resolve().parents[1] / "repomap" / "fixtures" / "sample_repo"
REPO = "pallets/itsdangerous"
URL = "https://github.com/pallets/itsdangerous"
SHA = "b" * 40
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
        worker_shutdown_grace_s=5.0,
    )


def report_of(outcomes: list[TestOutcome], status: BaselineStatus = BaselineStatus.FAILED) -> SandboxReport:
    tests = [TestCaseResult(nodeid=f"tests/test_a.py::t{i}", outcome=o) for i, o in enumerate(outcomes)]
    return SandboxReport(
        status=status,
        python="3.13",
        image_id="sha256:fake",
        container="fake",
        total=len(tests),
        passed=outcomes.count(TestOutcome.PASSED),
        failed=outcomes.count(TestOutcome.FAILED),
        tests=tests,
    )


async def copy_fixture(run: RunRecord, workspace: Path, settings: Settings) -> None:
    await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
    await asyncio.to_thread(shutil.copytree, FIXTURE_REPO, workspace, dirs_exist_ok=True)


async def create(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), REPO, URL, "main", SHA)


async def load(engine: AsyncEngine, settings: Settings, run_id: UUID) -> RunRecord:
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run_id)
    assert record is not None
    return record


async def stored(engine: AsyncEngine, settings: Settings, run_id: UUID) -> StoredBaseline | None:
    async with transaction(engine, settings) as conn:
        return await get_baseline(conn, run_id)


async def drive_until(
    engine: AsyncEngine, settings: Settings, pipeline: Callable, run_id: UUID, wanted: RunStatus
) -> None:
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(engine, settings, stop, pipeline, WORKER))
    deadline = time.monotonic() + 15
    try:
        while (await load(engine, settings, run_id)).status != wanted:
            assert time.monotonic() < deadline, "run did not reach the wanted status"
            assert not worker.done()
            await asyncio.sleep(0.05)
    finally:
        stop.set()
        await worker


def sandbox_returning(report: SandboxReport) -> Callable[[RunRecord, Path, Settings], Awaitable[SandboxReport]]:
    async def sandbox(run: RunRecord, workspace: Path, settings: Settings) -> SandboxReport:
        return report

    return sandbox


async def test_repo_outcome_still_ends_done_with_its_baseline(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    sandbox = sandbox_returning(report_of([], BaselineStatus.INSTALL_FAILED))
    pipeline = partial(run_pipeline, sandbox=sandbox, scanner=empty_scan, clone=copy_fixture)

    await drive_until(db_engine, settings, pipeline, run.id, RunStatus.DONE)

    baseline = await stored(db_engine, settings, run.id)
    assert baseline is not None and baseline.report.status == BaselineStatus.INSTALL_FAILED


async def test_unavailable_sandbox_is_retried(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    calls = 0

    async def flaky(run: RunRecord, workspace: Path, settings: Settings) -> SandboxReport:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AppError(ErrorCode.SANDBOX_UNAVAILABLE, "Docker restarting", {"reason": "daemon_unreachable"})
        return report_of([TestOutcome.PASSED], BaselineStatus.PASSED)

    await drive_until(
        db_engine,
        settings,
        partial(run_pipeline, sandbox=flaky, scanner=empty_scan, clone=copy_fixture),
        run.id,
        RunStatus.DONE,
    )

    done = await load(db_engine, settings, run.id)
    assert done.attempts == 2
    baseline = await stored(db_engine, settings, run.id)
    assert baseline is not None and baseline.report.status == BaselineStatus.PASSED


async def test_broken_sandbox_fails_the_run_without_a_baseline(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)

    async def broken(run: RunRecord, workspace: Path, settings: Settings) -> SandboxReport:
        raise AppError(ErrorCode.SANDBOX_FAILED, "Sandbox step failed: create", {"reason": "create"})

    await drive_until(
        db_engine,
        settings,
        partial(run_pipeline, sandbox=broken, scanner=empty_scan, clone=copy_fixture),
        run.id,
        RunStatus.FAILED,
    )

    failed = await load(db_engine, settings, run.id)
    assert (failed.error_code, failed.attempts) == ("sandbox_failed", 1)
    assert await stored(db_engine, settings, run.id) is None


async def test_stored_tests_are_capped_with_failures_kept(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    capped = settings.model_copy(update={"baseline_max_stored_tests": 2})
    outcomes = [TestOutcome.PASSED] * 5 + [TestOutcome.FAILED] + [TestOutcome.PASSED] * 3
    pipeline = partial(
        run_pipeline, sandbox=sandbox_returning(report_of(outcomes)), scanner=empty_scan, clone=copy_fixture
    )

    await drive_until(db_engine, capped, pipeline, run.id, RunStatus.DONE)

    baseline = await stored(db_engine, settings, run.id)
    assert baseline is not None
    assert [case.outcome for case in baseline.report.tests] == [TestOutcome.PASSED, TestOutcome.FAILED]
    assert (baseline.report.total, baseline.report.tests_truncated) == (9, True)
    async with transaction(db_engine, settings) as conn:
        history = await list_events(conn, run.id, 0, 100)
    [ready] = [event for event in history if event.type == EventType.BASELINE_READY]
    assert ready.data["total"] == 9 and ready.data["failed"] == 1


async def test_lost_lease_stores_no_baseline(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    claimed = await claim_one(db_engine, settings, WORKER)
    assert claimed is not None and claimed.id == run.id
    stale = claimed.model_copy(update={"lease_token": uuid4()})
    result = PipelineResult(map_schema_version=1, map_config_hash="h", baseline=report_of([TestOutcome.PASSED]))

    record = await finish_job(db_engine, stale, settings, JobOutcome(kind=OutcomeKind.COMPLETE), result)

    assert record is None
    assert await stored(db_engine, settings, run.id) is None
    assert (await load(db_engine, settings, run.id)).status == RunStatus.RUNNING


async def test_upsert_replaces_an_earlier_baseline(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)

    async with transaction(db_engine, settings) as conn:
        await upsert_baseline(conn, run.id, SHA, report_of([TestOutcome.FAILED]))
    async with transaction(db_engine, settings) as conn:
        await upsert_baseline(conn, run.id, SHA, report_of([TestOutcome.PASSED], BaselineStatus.PASSED))

    baseline = await stored(db_engine, settings, run.id)
    assert baseline is not None and baseline.report.status == BaselineStatus.PASSED
    assert baseline.updated_at >= baseline.created_at
