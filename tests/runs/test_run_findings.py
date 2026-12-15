import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.main import lifespan
from app.runs.controller import encode_seq_cursor
from app.runs.model import EventType, RunRecord, RunStatus
from app.runs.repository import findings, get_run, insert_run, list_events, store_scan
from app.scanners.model import ScanTool, Severity
from app.worker.controller import checkpoint_scan, claim_one, finish_job
from app.worker.model import JobOutcome, OutcomeKind, PipelineResult
from tests.auth.helpers import act_as_admin
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import build_settings
from tests.scanners.fakes import finding, scan_report_of

SHA = "f" * 40


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(tmp_path, database_url=migrated_database_url)


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def planted_findings() -> list:
    found = [
        finding("F821", Severity.HIGH, "a.py", 10),
        finding("B602", Severity.HIGH, "a.py", 18, ScanTool.BANDIT),
        finding("B006", Severity.MEDIUM, "a.py", 4),
        finding("B506", Severity.MEDIUM, "b.py", 24, ScanTool.BANDIT),
        finding("B007", Severity.LOW, "c.py", 2),
    ]
    return found + [finding("B006", Severity.MEDIUM, f"m{i}.py", 1) for i in range(20)]


async def queued_run(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), "a/b", "https://github.com/a/b", "main", SHA)


async def scanned_run(engine: AsyncEngine, settings: Settings) -> RunRecord:
    run = await queued_run(engine, settings)
    async with transaction(engine, settings) as conn:
        await store_scan(conn, run.id, scan_report_of(planted_findings()))
    return run


async def count_findings(engine: AsyncEngine, settings: Settings, run_id) -> int:
    async with transaction(engine, settings) as conn:
        query = select(func.count()).select_from(findings).where(findings.c.run_id == run_id)
        return (await conn.execute(query)).scalar_one()


async def test_findings_of_a_run(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/findings", params={"limit": 3})

    assert response.status_code == 200
    body = response.json()
    assert (body["run_id"], body["commit_sha"]) == (str(run.id), SHA)
    assert body["scan"]["status"] == "ok" and body["scan"]["total"] == 25
    assert body["scan"]["by_severity"] == {"high": 2, "medium": 22, "low": 1}
    first = body["items"][0]
    assert (first["seq"], first["source"], first["status"], first["tool"]) == (1, "scanner", "unverified", "ruff")
    assert (first["rule_id"], first["severity"], first["file_path"], first["line"]) == ("F821", "high", "a.py", 10)
    assert "fingerprint" not in first and "run_id" not in first
    assert body["next_cursor"]


async def test_pages_have_no_gaps_or_duplicates(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_run(db_engine, settings)
    seen: list[int] = []
    cursor = None
    while True:
        params = {"limit": 4} | ({"cursor": cursor} if cursor else {})
        body = (await api.get(f"/runs/{run.id}/findings", params=params)).json()
        seen += [item["seq"] for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert seen == list(range(1, 26))


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"severity": "high"}, [("F821", "a.py"), ("B602", "a.py")]),
        ({"tool": "bandit"}, [("B602", "a.py"), ("B506", "b.py")]),
        ({"rule": "B007"}, [("B007", "c.py")]),
        ({"tool": "bandit", "severity": "medium"}, [("B506", "b.py")]),
        ({"rule": "B999"}, []),
    ],
)
async def test_filters(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings, params: dict, expected: list
) -> None:
    run = await scanned_run(db_engine, settings)

    body = (await api.get(f"/runs/{run.id}/findings", params=params)).json()

    assert [(item["rule_id"], item["file_path"]) for item in body["items"]] == expected
    assert body["scan"]["total"] == 25


async def test_filtered_pages_have_no_gaps(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_run(db_engine, settings)
    first = (await api.get(f"/runs/{run.id}/findings", params={"severity": "medium", "limit": 15})).json()
    second = (
        await api.get(
            f"/runs/{run.id}/findings", params={"severity": "medium", "limit": 15, "cursor": first["next_cursor"]}
        )
    ).json()

    items = first["items"] + second["items"]
    assert len(items) == 22 and len({item["seq"] for item in items}) == 22
    assert second["next_cursor"] is None


async def test_storing_the_same_scan_twice_keeps_one_copy(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_run(db_engine, settings)

    async with transaction(db_engine, settings) as conn:
        inserted = await store_scan(conn, run.id, scan_report_of(planted_findings()))

    assert inserted == 0
    assert await count_findings(db_engine, settings, run.id) == 25


async def test_empty_scan_still_counts_as_ready(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        await store_scan(conn, run.id, scan_report_of([]))

    body = (await api.get(f"/runs/{run.id}/findings")).json()

    assert (body["items"], body["next_cursor"], body["scan"]["total"]) == ([], None, 0)


async def test_unknown_run_is_404(api: AsyncClient) -> None:
    response = await api.get(f"/runs/{uuid4()}/findings")

    assert_error_shape(response, 404, "run_not_found")


async def test_run_without_scan_is_409(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/findings")

    error = assert_error_shape(response, 409, "scan_not_ready")
    assert error["details"] == {"run_id": str(run.id), "status": "queued"}


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "not-base64!"},
        {"cursor": "eyJzIjoiYSJ9"},
        {"cursor": "eyJzIjp0cnVlfQ"},
        {"cursor": "eyJzIjotMX0"},
        {"cursor": "a" * 300},
        {"limit": 0},
        {"limit": 201},
        {"severity": "critical"},
        {"tool": "mypy"},
        {"rule": "B0 06"},
        {"rule": "x" * 41},
    ],
)
async def test_bad_query_is_422(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings, params: dict[str, object]
) -> None:
    run = await scanned_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/findings", params=params)

    assert_error_shape(response, 422, "validation_error")


async def test_cursor_past_the_end_gives_an_empty_page(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await scanned_run(db_engine, settings)

    body = (await api.get(f"/runs/{run.id}/findings", params={"cursor": encode_seq_cursor(999)})).json()

    assert (body["items"], body["next_cursor"]) == ([], None)


async def test_scan_checkpoint_stores_findings_and_scan_ready(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)
    claimed = await claim_one(db_engine, settings, "w")
    assert claimed is not None

    await checkpoint_scan(db_engine, claimed, settings, scan_report_of(planted_findings()))
    record = await finish_job(
        db_engine,
        claimed,
        settings,
        JobOutcome(kind=OutcomeKind.COMPLETE),
        PipelineResult(map_schema_version=1, map_config_hash="h"),
    )

    assert record is not None and record.status == RunStatus.DONE
    assert await count_findings(db_engine, settings, run.id) == 25
    async with transaction(db_engine, settings) as conn:
        history = await list_events(conn, run.id, 0, 100)
    [ready] = [event for event in history if event.type == EventType.SCAN_READY]
    assert ready.data["total"] == 25 and ready.data["by_severity"]["high"] == 2
    assert "a.py" not in str(ready.data)


async def test_lost_lease_stores_no_findings(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)
    claimed = await claim_one(db_engine, settings, "w")
    assert claimed is not None
    stale = claimed.model_copy(update={"lease_token": uuid4()})

    with pytest.raises(AppError) as caught:
        await checkpoint_scan(db_engine, stale, settings, scan_report_of(planted_findings()))

    assert caught.value.code == ErrorCode.LEASE_LOST
    assert await count_findings(db_engine, settings, run.id) == 0
    async with transaction(db_engine, settings) as conn:
        current = await get_run(conn, run.id)
    assert current is not None and current.scan_summary is None


async def test_concurrent_reads_while_storing(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)

    async def store() -> None:
        async with transaction(db_engine, settings) as conn:
            await store_scan(conn, run.id, scan_report_of(planted_findings()))

    await asyncio.gather(store(), store(), store())

    assert await count_findings(db_engine, settings, run.id) == 25
