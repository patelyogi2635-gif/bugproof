import asyncio
import os
import time
from functools import partial
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.llm.controller import build_llm_runtime, close_llm_runtime
from app.llm.repository import llm_calls, make_db_recorder
from app.report.controller import get_run_report, render_report_markdown
from app.runs.controller import get_run_finding, get_run_findings
from app.runs.model import FindingSource, FindingStatus, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run
from app.sandbox.model import SandboxInfo
from app.worker.controller import make_agent, make_sandbox, run_pipeline, run_worker, sweep_sandbox_containers
from tests.agent.fakes import network_test_settings
from tests.agent.test_agent_docker import copy_seeded
from tests.sandbox.docker_helpers import containers_of
from tests.scanners.fakes import empty_scan

KEY_ENV = "BUGPROOF_TEST_GROQ_API_KEY"

pytestmark = [pytest.mark.network, pytest.mark.skipif(not os.environ.get(KEY_ENV), reason=f"{KEY_ENV} is not set")]


async def failure_report(engine: AsyncEngine, settings: Settings, run: RunRecord) -> dict[str, object]:
    """Collect what explains a failed run: its error fields and every LLM call that did not answer.

    Args:
        engine: Test engine.
        settings: Settings.
        run: The finished run.

    Returns:
        A dict for the assertion message (no prompts, no keys).
    """
    query = (
        select(llm_calls.c.step, llm_calls.c.model, llm_calls.c.status, llm_calls.c.error_code, llm_calls.c.http_status)
        .where(llm_calls.c.run_id == run.id, llm_calls.c.status != "ok")
        .order_by(llm_calls.c.created_at)
    )
    async with transaction(engine, settings) as conn:
        failed_calls = [dict(row._mapping) for row in (await conn.execute(query)).all()]
    return {
        "status": run.status.value,
        "error_code": run.error_code,
        "error_message": run.error_message,
        "attempts": run.attempts,
        "agent_summary": run.agent_summary,
        "failed_llm_calls": failed_calls,
    }


@pytest.mark.timeout(1500)
async def test_real_groq_confirms_and_fixes_the_seeded_bug(
    db_engine: AsyncEngine, sandbox_info: SandboxInfo, tmp_path
) -> None:
    key = os.environ[KEY_ENV]
    settings: Settings = network_test_settings(tmp_path, key)
    async with transaction(db_engine, settings) as conn:
        run = await insert_run(conn, uuid4(), "a/seeded", "https://github.com/a/seeded", "main", "a" * 40)
    runtime = build_llm_runtime(settings, recorder=make_db_recorder(db_engine, settings))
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
        deadline = time.monotonic() + 1450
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

    assert (current.status, current.error_code) == (RunStatus.DONE, None), await failure_report(
        db_engine, settings, current
    )
    page = await get_run_findings(db_engine, run.id, settings, source=FindingSource.AGENT)
    proven = [item for item in page.items if item.status in (FindingStatus.CONFIRMED, FindingStatus.FIXED)]
    assert any(item.file_path == "seeded/chunks.py" and item.line in range(10, 17) for item in proven), [
        (item.seq, item.status, item.line, item.title) for item in page.items
    ]
    detail = await get_run_finding(db_engine, run.id, proven[0].seq, settings)
    assert detail.evidence is not None and "BUGPROOF_ACTUAL=" in (detail.evidence.verify_output or "")
    assert detail.status == FindingStatus.FIXED, (current.agent_summary, detail.fix)
    assert detail.fix is not None and detail.fix.suite is not None and detail.fix.suite["ok"]
    print(render_report_markdown(await get_run_report(db_engine, run.id, settings), settings))
    assert await containers_of(run.id, settings) == []
