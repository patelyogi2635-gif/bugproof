import asyncio
import json
import shutil
import time
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.model import FixReason, FixStatus, RejectReason
from app.core.config import Settings
from app.core.db import transaction
from app.report.controller import get_run_report, render_report_markdown
from app.runs.controller import get_run_finding, get_run_findings
from app.runs.model import EventType, FindingSource, FindingStatus, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run, list_events
from app.sandbox.model import SandboxInfo
from app.worker.controller import make_agent, make_sandbox, run_pipeline, run_worker, sweep_sandbox_containers
from tests.agent.fakes import (
    CHUNK_HYPOTHESIS,
    CHUNK_REPRO,
    SEEDED,
    WRONG_EXPECTATION_HYPOTHESIS,
    WRONG_EXPECTATION_REPRO,
    hunt_answer,
    hypothesis_with,
    replies,
    repro_answer,
)
from tests.llm.fakes import GROQ_HOST, GROQ_KEY, OPENROUTER_KEY, fake_llm
from tests.sandbox.docker_helpers import containers_of, small_settings
from tests.scanners.fakes import empty_scan

SHA = "d" * 40
BROKEN_IMPORT_HYPOTHESIS = hypothesis_with(claim="chunk fails for a size of one", severity="low")
BROKEN_IMPORT_REPRO = """from seeded.chunks import chunk, chunk_all


def test_size_one() -> None:
    actual = chunk_all([1], 1)
    assert actual == [[1]], f"BUGPROOF_ACTUAL={actual!r}"
"""
BUGGY_RANGE = "range(0, len(items) - size + 1, size)"


def range_fix(replace: str) -> str:
    edit = {"file": "seeded/chunks.py", "search": BUGGY_RANGE, "replace": replace}
    return json.dumps({"action": "final", "patch": {"edits": [edit], "rationale": "keep the last chunk"}})


@pytest.fixture
def settings(sandbox_info: SandboxInfo, tmp_path: Path) -> Settings:
    return small_settings(
        tmp_path / "workspaces",
        groq_api_key=GROQ_KEY,
        openrouter_api_key=OPENROUTER_KEY,
        llm_groq_small_model=None,
        agent_llm_concurrency=1,
        agent_verify_attempts=1,
        worker_lease_s=1.5,
        worker_lease_safety_margin_s=0.3,
        worker_heartbeat_retry_s=0.05,
        worker_poll_interval_s=0.05,
        worker_retry_base_s=0.0,
        worker_shutdown_grace_s=5.0,
    )


async def copy_seeded(run: RunRecord, workspace: Path, settings: Settings) -> None:
    await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
    await asyncio.to_thread(shutil.copytree, SEEDED, workspace, dirs_exist_ok=True)


async def load(engine: AsyncEngine, settings: Settings, run: RunRecord) -> RunRecord:
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run.id)
    assert record is not None
    return record


@pytest.mark.timeout(240)
async def test_seeded_bug_is_confirmed_and_fixed_in_a_real_session(
    db_engine: AsyncEngine, settings: Settings, sandbox_info: SandboxInfo
) -> None:
    async with transaction(db_engine, settings) as conn:
        run = await insert_run(conn, uuid4(), "a/seeded", "https://github.com/a/seeded", "main", SHA)
    script = {
        GROQ_HOST: replies(
            hunt_answer(CHUNK_HYPOTHESIS, WRONG_EXPECTATION_HYPOTHESIS, BROKEN_IMPORT_HYPOTHESIS),
            repro_answer(CHUNK_REPRO),
            repro_answer(WRONG_EXPECTATION_REPRO),
            repro_answer(BROKEN_IMPORT_REPRO),
            range_fix("range(0, len(items) + 1, size)"),
            range_fix("range(0, len(items), size)"),
        )
    }
    fake = fake_llm(script, settings)
    pipeline = partial(
        run_pipeline,
        sandbox=make_sandbox(sandbox_info),
        scanner=empty_scan,
        agent=make_agent(fake.runtime),
        clone=copy_seeded,
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(
        run_worker(db_engine, settings, stop, pipeline, "agent-worker", container_sweeper=sweep_sandbox_containers)
    )
    try:
        deadline = time.monotonic() + 220
        while (await load(db_engine, settings, run)).status not in {RunStatus.DONE, RunStatus.FAILED}:
            assert time.monotonic() < deadline and not worker.done()
            await asyncio.sleep(0.2)
    finally:
        stop.set()
        await worker

    done = await load(db_engine, settings, run)
    assert (done.status, done.error_code) == (RunStatus.DONE, None)
    assert done.agent_summary is not None
    assert (done.agent_summary["confirmed"], done.agent_summary["rejected"]) == (1, 2)
    assert (done.agent_summary["fixed"], done.agent_summary["fix_failed"]) == (1, 0)
    page = await get_run_findings(db_engine, run.id, settings, source=FindingSource.AGENT)
    assert [(item.seq, item.status) for item in page.items] == [
        (1, FindingStatus.FIXED),
        (2, FindingStatus.REJECTED),
        (3, FindingStatus.REJECTED),
    ]
    confirmed = await get_run_finding(db_engine, run.id, 1, settings)
    assert confirmed.evidence is not None
    assert confirmed.evidence.repro_test == CHUNK_REPRO
    assert confirmed.evidence.failure is not None and confirmed.evidence.failure["actual"] == "[[1, 2], [3, 4]]"
    assert "no item is ever dropped" in confirmed.evidence.cited_evidence[0]["cited_text"]
    fix = confirmed.fix
    assert fix is not None and (fix.status, fix.attempts, fix.reason) == (FixStatus.FIXED, 2, None)
    assert "+    return [items[start : start + size] for start in range(0, len(items), size)]" in (fix.diff or "")
    assert fix.suite is not None and fix.suite["ok"] and fix.suite["passed"] == 2 and fix.suite["lost_passes"] == []
    wrong = await get_run_finding(db_engine, run.id, 2, settings)
    assert wrong.evidence is not None and wrong.evidence.verdict_reason == RejectReason.UNEXPECTED_FAILURE
    assert "BUGPROOF_ACTUAL=6" in (wrong.evidence.verify_output or "")
    broken = await get_run_finding(db_engine, run.id, 3, settings)
    assert broken.evidence is not None and broken.evidence.verdict_reason == RejectReason.COLLECTION_ERROR
    async with transaction(db_engine, settings) as conn:
        history = await list_events(conn, run.id, 0, 200)
    steps = [event.data.get("step") for event in history if event.type == EventType.STEP_FINISHED]
    assert steps == ["clone", "map", "baseline", "scan", "hunt", "triage", "verify", "fix", "report"]
    assert sum(event.type == EventType.FINDING_VERIFIED for event in history) == 3
    assert [event.data["status"] for event in history if event.type == EventType.FINDING_FIXED] == ["fixed"]
    report = await get_run_report(db_engine, run.id, settings)
    assert [bug.seq for bug in report.fixed] == [1] and report.counts.rejected == 2
    markdown = render_report_markdown(report, settings)
    assert "## Confirmed and fixed" in markdown and "passes with the fix" in markdown
    assert FixReason.REGRESSION.value not in markdown
    assert await containers_of(run.id, settings) == []
