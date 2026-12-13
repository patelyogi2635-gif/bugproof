import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.llm.controller import build_llm_runtime, close_llm_runtime
from app.llm.model import LLMRuntime
from app.llm.repository import make_db_recorder
from app.runs.repository import runs
from app.sandbox.model import SandboxInfo
from evals.controller import load_benchmark, run_eval
from evals.model import RepStatus
from tests.agent.fakes import hunt_answer, hypothesis_with, replies, repro_answer
from tests.llm.fakes import GROQ_HOST, GROQ_KEY, OPENROUTER_KEY, scripted_transport
from tests.sandbox.docker_helpers import small_settings
from tests.scanners.fakes import empty_scan

BENCHMARK = Path(__file__).resolve().parents[2] / "evals" / "repos"
SHA = "b" * 40


def hypothesis(
    file: str, line: int, function: str, claim: str, expected: str, actual: str, evidence_line: int, severity: str
) -> dict:
    return hypothesis_with(
        file=file,
        line=line,
        function=function,
        claim=claim,
        expected=expected,
        predicted_actual={"kind": "returns", "value": actual},
        evidence=[{"kind": "docstring", "file": file, "line": evidence_line, "explanation": "The docstring says so."}],
        test_idea=expected,
        severity=severity,
    )


OVERLAPS = hypothesis(
    "intervals/ranges.py",
    15,
    "overlaps",
    "touching intervals do not overlap",
    "overlaps(1, 3, 3, 5) is True",
    "False",
    4,
    "high",
)
LENGTH = hypothesis("intervals/ranges.py", 28, "length", "length goes negative", "length(5, 1) == 0", "-3", 19, "low")
MEDIAN = hypothesis(
    "cleanstats/stats.py",
    36,
    "median",
    "median picks the lower middle",
    "median([1, 2, 3, 4]) == 2.5",
    "2",
    19,
    "medium",
)
OVERLAPS_REPRO = """from intervals.ranges import overlaps


def test_touching() -> None:
    actual = overlaps(1, 3, 3, 5)
    assert actual == True, f"BUGPROOF_ACTUAL={actual!r}"
"""
LENGTH_REPRO = """from intervals.ranges import length


def test_reversed() -> None:
    actual = length(5, 1)
    assert actual == 0, f"BUGPROOF_ACTUAL={actual!r}"
"""
MEDIAN_REPRO = """from cleanstats.stats import median


def test_even() -> None:
    actual = median([1, 2, 3, 4])
    assert actual == 2.5, f"BUGPROOF_ACTUAL={actual!r}"
"""
OVERLAPS_FIX = json.dumps(
    {
        "action": "final",
        "patch": {
            "edits": [
                {
                    "file": "intervals/ranges.py",
                    "search": "return a_start < b_end and b_start < a_end",
                    "replace": "return a_start <= b_end and b_start <= a_end",
                }
            ],
            "rationale": "closed intervals include their end points",
        },
    }
)


@pytest.fixture
def settings(sandbox_info: SandboxInfo, tmp_path: Path) -> Settings:
    return small_settings(
        tmp_path / "workspaces",
        groq_api_key=GROQ_KEY,
        openrouter_api_key=OPENROUTER_KEY,
        llm_groq_small_model=None,
        agent_llm_concurrency=1,
        agent_verify_attempts=1,
        worker_max_jobs=1,
        worker_lease_s=1.5,
        worker_lease_safety_margin_s=0.3,
        worker_heartbeat_retry_s=0.05,
        worker_poll_interval_s=0.05,
        worker_retry_base_s=0.0,
        worker_shutdown_grace_s=5.0,
        eval_repo_timeout_s=200.0,
        eval_poll_interval_s=0.2,
    )


def scripted_runtime(engine: AsyncEngine, settings: Settings, script: dict) -> LLMRuntime:
    return build_llm_runtime(
        settings, transport=scripted_transport(script, []), recorder=make_db_recorder(engine, settings)
    )


async def count_runs(engine: AsyncEngine, settings: Settings) -> int:
    async with transaction(engine, settings) as conn:
        return int((await conn.execute(select(func.count()).select_from(runs))).scalar_one())


@pytest.mark.timeout(480)
async def test_harness_scores_a_seeded_and_a_clean_repo_then_resumes(
    db_engine: AsyncEngine, settings: Settings, sandbox_info: SandboxInfo, tmp_path: Path
) -> None:
    repos = load_benchmark(BENCHMARK, ["clean", "intervals"])
    results = tmp_path / "results"
    script = {
        GROQ_HOST: replies(
            hunt_answer(MEDIAN),
            repro_answer(MEDIAN_REPRO),
            hunt_answer(OVERLAPS, LENGTH),
            repro_answer(OVERLAPS_REPRO),
            repro_answer(LENGTH_REPRO),
            OVERLAPS_FIX,
        )
    }
    runtime = scripted_runtime(db_engine, settings, script)
    try:
        report = await run_eval(
            db_engine,
            settings,
            repos,
            results,
            1,
            False,
            info=sandbox_info,
            runtime=runtime,
            scanner=empty_scan,
            stop=asyncio.Event(),
            sha=SHA,
        )
    finally:
        await close_llm_runtime(runtime)

    assert report is not None
    assert script[GROQ_HOST] == []
    rows = {row.repo: row for row in report.repos}
    assert rows["intervals"].status == RepStatus.DONE
    assert (rows["intervals"].recall, rows["intervals"].precision, rows["intervals"].llm_precision) == (1.0, 1.0, 0.5)
    assert (rows["intervals"].hypotheses, rows["intervals"].rejected, rows["intervals"].fixed) == (2, 1, 1)
    assert (rows["intervals"].holdout_passed, rows["intervals"].holdout_total, rows["intervals"].regressions) == (
        1,
        1,
        0,
    )
    assert rows["intervals"].llm_calls == 4 and rows["intervals"].tokens == 600
    assert (rows["clean"].hypotheses, rows["clean"].rejected, rows["clean"].false_confirms) == (1, 1, 0)
    total = report.totals[0]
    assert (total.recall, total.precision, total.false_confirms, total.fix_rate) == (1.0, 1.0, 0, 1.0)
    assert report.unmatched == []
    assert report.metadata.git_sha == SHA and report.metadata.repetitions == 1
    assert report.metadata.bugproof_version == settings.app_version
    stored = json.loads((results / "results.json").read_text(encoding="utf-8"))
    assert stored["spread"]["recall"] == {"mean": 1.0, "min": 1.0, "max": 1.0}
    markdown = (results / "results.md").read_text(encoding="utf-8")
    assert "| intervals | 1 | done | 1 | 1 | 2 | 1 | 1 | 1 | 1 | 1/1 | 0 | 4 | 600 |" in markdown
    assert sorted(path.name for path in (results / "runs").iterdir()) == ["clean-1.json", "intervals-1.json"]
    assert await count_runs(db_engine, settings) == 2

    idle = scripted_runtime(db_engine, settings, {})
    try:
        again = await run_eval(
            db_engine,
            settings,
            repos,
            results,
            1,
            False,
            info=sandbox_info,
            runtime=idle,
            scanner=empty_scan,
            stop=asyncio.Event(),
            sha=SHA,
        )
    finally:
        await close_llm_runtime(idle)

    assert again is not None and again.repos == report.repos
    assert await count_runs(db_engine, settings) == 2


async def run_status(engine: AsyncEngine, settings: Settings) -> list[tuple[str, str | None]]:
    async with transaction(engine, settings) as conn:
        rows = (await conn.execute(select(runs.c.status, runs.c.error_code).order_by(runs.c.created_at))).all()
    return [(row.status, row.error_code) for row in rows]


@pytest.mark.timeout(240)
async def test_a_stuck_repo_times_out_and_a_stop_leaves_nothing_queued(
    db_engine: AsyncEngine, settings: Settings, sandbox_info: SandboxInfo, tmp_path: Path
) -> None:
    repos = load_benchmark(BENCHMARK, ["clean"])
    results = tmp_path / "results"
    settings = settings.model_copy(update={"eval_repo_timeout_s": 8.0, "llm_call_timeout_s": 120.0})
    hanging = scripted_runtime(db_engine, settings, {GROQ_HOST: [60]})
    try:
        report = await run_eval(
            db_engine,
            settings,
            repos,
            results,
            1,
            False,
            info=sandbox_info,
            runtime=hanging,
            scanner=empty_scan,
            stop=asyncio.Event(),
            sha=SHA,
        )
    finally:
        await close_llm_runtime(hanging)

    assert report is not None and report.repos[0].status == RepStatus.TIMEOUT
    assert await run_status(db_engine, settings) == [("failed", "eval_timeout")]

    stop = asyncio.Event()
    stop.set()
    idle = scripted_runtime(db_engine, settings, {GROQ_HOST: [60]})
    try:
        interrupted = await run_eval(
            db_engine,
            settings,
            repos,
            results,
            1,
            False,
            info=sandbox_info,
            runtime=idle,
            scanner=empty_scan,
            stop=stop,
            sha=SHA,
        )
    finally:
        await close_llm_runtime(idle)

    assert interrupted is None
    assert await run_status(db_engine, settings) == [("failed", "eval_timeout"), ("failed", "eval_interrupted")]
    stored = json.loads((results / "runs" / "clean-1.json").read_text(encoding="utf-8"))
    assert stored["status"] == "timeout"
