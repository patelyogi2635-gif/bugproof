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
from app.runs.controller import get_run_baseline, get_run_findings
from app.runs.model import EventType, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run, list_events
from app.sandbox.controller import build_create_args, container_labels, container_name, docker_control, remove_container
from app.sandbox.model import BaselineStatus, SandboxInfo, SandboxReport, TestOutcome
from app.scanners.model import ScanStatus, ScanTool, Severity
from app.worker.controller import (
    claim_one,
    make_sandbox,
    make_scanner,
    run_pipeline,
    run_worker,
    sweep_sandbox_containers,
)
from tests.sandbox.docker_helpers import SANDBOX_FIXTURES, containers_of, small_settings
from tests.scanners.fakes import empty_scan
from tests.scanners.test_scan_docker import PLANTED, PLANTED_FINDINGS
from tests.worker.fakes import as_session

WORKER = "test-worker"
REPO = "a/b"
URL = "https://github.com/a/b"
SHA = "c" * 40


@pytest.fixture
def settings(sandbox_info: SandboxInfo, tmp_path: Path) -> Settings:
    return small_settings(
        tmp_path / "workspaces",
        worker_lease_s=1.5,
        worker_lease_safety_margin_s=0.3,
        worker_heartbeat_retry_s=0.05,
        worker_poll_interval_s=0.05,
        worker_sweep_interval_s=0.1,
        worker_retry_base_s=0.0,
        worker_shutdown_grace_s=5.0,
        sandbox_sweep_interval_s=0.2,
    )


def copy_fixture(name: str, root: Path = SANDBOX_FIXTURES) -> Callable[[RunRecord, Path, Settings], Awaitable[None]]:
    async def clone(run: RunRecord, workspace: Path, settings: Settings) -> None:
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
        await asyncio.to_thread(shutil.copytree, root / name, workspace, dirs_exist_ok=True)

    return clone


async def create(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), REPO, URL, "main", SHA)


async def load(engine: AsyncEngine, settings: Settings, run_id: UUID) -> RunRecord:
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run_id)
    assert record is not None
    return record


async def wait_until(condition: Callable[[], Awaitable[bool]], limit_s: float) -> None:
    deadline = time.monotonic() + limit_s
    while not await condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.2)


@pytest.mark.timeout(180)
async def test_run_reaches_done_with_a_real_baseline(
    db_engine: AsyncEngine, settings: Settings, sandbox_info: SandboxInfo
) -> None:
    run = await create(db_engine, settings)
    pipeline = partial(
        run_pipeline,
        sandbox=make_sandbox(sandbox_info),
        scanner=make_scanner(sandbox_info),
        clone=copy_fixture(PLANTED.name, PLANTED.parent),
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(
        run_worker(db_engine, settings, stop, pipeline, WORKER, container_sweeper=sweep_sandbox_containers)
    )
    try:

        async def finished() -> bool:
            assert not worker.done()
            return (await load(db_engine, settings, run.id)).status in {RunStatus.DONE, RunStatus.FAILED}

        await wait_until(finished, 150)
    finally:
        stop.set()
        await worker

    done = await load(db_engine, settings, run.id)
    assert (done.status, done.error_code) == (RunStatus.DONE, None)
    baseline = await get_run_baseline(db_engine, run.id, TestOutcome.FAILED, settings)
    assert (baseline.status, baseline.total, baseline.passed, baseline.failed) == (BaselineStatus.FAILED, 2, 1, 1)
    assert [case.nodeid for case in baseline.tests] == ["tests.test_app_code::test_broken_total"]
    assert baseline.image_id == sandbox_info.image_id
    page = await get_run_findings(db_engine, run.id, settings)
    assert page.scan.status == ScanStatus.OK and page.scan.image_id == sandbox_info.image_id
    assert {(f.tool.value, f.rule_id, f.file_path, f.line) for f in page.items} == PLANTED_FINDINGS
    assert [f.severity for f in page.items] == sorted((f.severity for f in page.items), key=list(Severity).index)
    bandit_only = await get_run_findings(db_engine, run.id, settings, tool=ScanTool.BANDIT)
    assert {f.rule_id for f in bandit_only.items} == {"B602", "B506", "B307"}
    async with transaction(db_engine, settings) as conn:
        history = await list_events(conn, run.id, 0, 100)
    steps = [event.data.get("step") for event in history if event.type == EventType.STEP_FINISHED]
    assert steps == ["clone", "map", "baseline", "scan"]
    assert await containers_of(run.id, settings) == []


@pytest.mark.timeout(120)
async def test_orphan_container_of_a_crashed_worker_is_swept(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await create(db_engine, settings)
    crashed = await claim_one(db_engine, settings, "crashed-worker")
    assert crashed is not None and crashed.lease_token is not None
    orphan = container_name(run.id, crashed.lease_token.hex)
    labels = container_labels(run.id, crashed.lease_token.hex, int(time.time()))
    info = SandboxInfo(image_id=settings.sandbox_image, pythons=settings.sandbox_python_versions)

    async def quick_sandbox(run: RunRecord, workspace: Path, settings: Settings) -> SandboxReport:
        return SandboxReport(status=BaselineStatus.NO_TESTS, image_id=info.image_id, container="fake")

    try:
        await docker_control(build_create_args(orphan, labels, info.image_id, False, settings), settings, "create")
        assert await containers_of(run.id, settings) == [orphan]
        pipeline = partial(
            run_pipeline, sandbox=as_session(quick_sandbox), scanner=empty_scan, clone=copy_fixture("passing")
        )
        stop = asyncio.Event()
        worker = asyncio.create_task(
            run_worker(db_engine, settings, stop, pipeline, WORKER, container_sweeper=sweep_sandbox_containers)
        )
        try:

            async def recovered_and_swept() -> bool:
                assert not worker.done()
                status = (await load(db_engine, settings, run.id)).status
                return status == RunStatus.DONE and await containers_of(run.id, settings) == []

            await wait_until(recovered_and_swept, 60)
        finally:
            stop.set()
            await worker
    finally:
        await remove_container(orphan, settings)

    assert (await load(db_engine, settings, run.id)).attempts == 2


@pytest.mark.timeout(120)
async def test_shutdown_during_the_baseline_leaves_no_container(
    db_engine: AsyncEngine, settings: Settings, sandbox_info: SandboxInfo
) -> None:
    run = await create(db_engine, settings)
    hasty = settings.model_copy(update={"worker_shutdown_grace_s": 0.5})
    pipeline = partial(
        run_pipeline, sandbox=make_sandbox(sandbox_info), scanner=empty_scan, clone=copy_fixture("hang_session")
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(db_engine, hasty, stop, pipeline, WORKER))

    async def container_running() -> bool:
        assert not worker.done()
        return bool(await containers_of(run.id, settings))

    await wait_until(container_running, 60)
    await asyncio.sleep(2)
    stop.set()
    await worker

    released = await load(db_engine, settings, run.id)
    assert (released.status, released.attempts) == (RunStatus.QUEUED, 0)
    assert await containers_of(run.id, settings) == []
