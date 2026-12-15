from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.main import lifespan
from app.runs.model import RunRecord
from app.runs.repository import insert_run
from app.sandbox.model import BaselineStatus, SandboxReport, TestCaseResult, TestOutcome
from app.sandbox.repository import upsert_baseline
from tests.auth.helpers import act_as_admin
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import build_settings

SHA = "e" * 40


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(tmp_path, database_url=migrated_database_url)


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def failing_report() -> SandboxReport:
    return SandboxReport(
        status=BaselineStatus.FAILED,
        python="3.13",
        image_id="sha256:" + "a" * 64,
        container="bugproof-sbx-internal-name",
        install_sources=[".", "group:tests"],
        install_exit_code=0,
        install_duration_s=3.5,
        test_exit_code=1,
        test_duration_s=1.25,
        test_output="1 failed, 2 passed",
        output_bytes=19,
        total=4,
        passed=2,
        failed=1,
        skipped=1,
        tests=[
            TestCaseResult(nodeid="tests/test_a.py::test_one", outcome=TestOutcome.PASSED, duration_ms=3),
            TestCaseResult(nodeid="tests/test_a.py::test_two", outcome=TestOutcome.FAILED, message="assert 1 == 2"),
            TestCaseResult(nodeid="tests/test_a.py::test_three", outcome=TestOutcome.PASSED),
            TestCaseResult(nodeid="tests/test_a.py::test_four", outcome=TestOutcome.SKIPPED, message="linux only"),
        ],
    )


async def queued_run(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), "a/b", "https://github.com/a/b", "main", SHA)


async def run_with_baseline(engine: AsyncEngine, settings: Settings) -> RunRecord:
    run = await queued_run(engine, settings)
    async with transaction(engine, settings) as conn:
        await upsert_baseline(conn, run.id, SHA, failing_report())
    return run


async def test_baseline_of_a_run(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await run_with_baseline(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/baseline")

    assert response.status_code == 200
    body = response.json()
    assert (body["run_id"], body["commit_sha"], body["status"]) == (str(run.id), SHA, "failed")
    assert (body["total"], body["passed"], body["failed"], body["errors"], body["skipped"]) == (4, 2, 1, 0, 1)
    assert body["install_sources"] == [".", "group:tests"]
    assert [case["outcome"] for case in body["tests"]] == ["passed", "failed", "passed", "skipped"]
    assert "container" not in body


@pytest.mark.parametrize(("outcome", "expected"), [("failed", 1), ("passed", 2), ("error", 0)])
async def test_filter_by_outcome_keeps_whole_run_counts(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings, outcome: str, expected: int
) -> None:
    run = await run_with_baseline(db_engine, settings)

    body = (await api.get(f"/runs/{run.id}/baseline", params={"outcome": outcome})).json()

    assert len(body["tests"]) == expected
    assert all(case["outcome"] == outcome for case in body["tests"])
    assert body["total"] == 4


async def test_bad_outcome_is_a_validation_error(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await run_with_baseline(db_engine, settings)

    assert_error_shape(await api.get(f"/runs/{run.id}/baseline", params={"outcome": "flaky"}), 422, "validation_error")


async def test_run_without_baseline_is_409(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)

    error = assert_error_shape(await api.get(f"/runs/{run.id}/baseline"), 409, "baseline_not_ready")

    assert error["details"] == {"run_id": str(run.id), "status": "queued"}


async def test_unknown_run_is_404(api: AsyncClient) -> None:
    assert_error_shape(await api.get(f"/runs/{uuid4()}/baseline"), 404, "run_not_found")
