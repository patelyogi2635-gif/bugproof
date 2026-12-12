import asyncio
import os
import time
from functools import partial
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.llm.controller import build_llm_runtime, close_llm_runtime
from app.runs.controller import get_run_finding, get_run_findings
from app.runs.model import FindingSource, FindingStatus, RunStatus
from app.runs.repository import get_run, insert_run
from app.sandbox.model import SandboxInfo
from app.worker.controller import make_agent, make_sandbox, run_pipeline, run_worker, sweep_sandbox_containers
from tests.agent.test_agent_docker import copy_seeded
from tests.sandbox.docker_helpers import containers_of, small_settings
from tests.scanners.fakes import empty_scan

KEY_ENV = "BUGPROOF_TEST_GROQ_API_KEY"

pytestmark = [pytest.mark.network, pytest.mark.skipif(not os.environ.get(KEY_ENV), reason=f"{KEY_ENV} is not set")]


@pytest.mark.timeout(900)
async def test_real_groq_confirms_the_seeded_bug(db_engine: AsyncEngine, sandbox_info: SandboxInfo, tmp_path) -> None:
    key = os.environ[KEY_ENV]
    settings: Settings = small_settings(
        tmp_path / "workspaces", groq_api_key=key, llm_provider_order=("groq",), worker_poll_interval_s=0.2
    )
    async with transaction(db_engine, settings) as conn:
        run = await insert_run(conn, uuid4(), "a/seeded", "https://github.com/a/seeded", "main", "a" * 40)
    runtime = build_llm_runtime(settings)
    pipeline = partial(
        run_pipeline,
        sandbox=make_sandbox(sandbox_info),
        scanner=empty_scan,
        agent=make_agent(runtime),
        clone=copy_seeded,
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(
        run_worker(db_engine, settings, stop, pipeline, "groq-e2e", container_sweeper=sweep_sandbox_containers)
    )
    try:
        deadline = time.monotonic() + 850
        while True:
            async with transaction(db_engine, settings) as conn:
                current = await get_run(conn, run.id)
            assert current is not None
            if current.status in {RunStatus.DONE, RunStatus.FAILED}:
                break
            assert time.monotonic() < deadline and not worker.done()
            await asyncio.sleep(1)
    finally:
        stop.set()
        await worker
        await close_llm_runtime(runtime)

    assert (current.status, current.error_code) == (RunStatus.DONE, None), current.agent_summary
    page = await get_run_findings(db_engine, run.id, settings, source=FindingSource.AGENT)
    confirmed = [item for item in page.items if item.status == FindingStatus.CONFIRMED]
    assert any(item.file_path == "seeded/chunks.py" and item.line in range(10, 17) for item in confirmed), [
        (item.seq, item.status, item.line, item.title) for item in page.items
    ]
    detail = await get_run_finding(db_engine, run.id, confirmed[0].seq, settings)
    assert detail.evidence is not None and "BUGPROOF_ACTUAL=" in (detail.evidence.verify_output or "")
    assert await containers_of(run.id, settings) == []
