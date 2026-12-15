from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.model import AgentPhase, AgentSummary, FixResult, FixStatus, RejectReason, SuiteCheck, Verdict
from app.core.config import Settings
from app.core.db import transaction
from app.main import lifespan
from app.runs.model import FindingStatus, RunRecord
from app.runs.repository import complete_run, fail_run, insert_run
from app.sandbox.model import BaselineStatus, SandboxReport
from app.worker.controller import agent_store, checkpoint_baseline, claim_one
from tests.agent.test_agent_db import chunk_fix, chunk_verdict, ranked_records, scanned_claim, verify_summary
from tests.auth.helpers import act_as_admin
from tests.repos.github_fakes import build_settings

DIFF = "--- a/seeded/chunks.py\n+++ b/seeded/chunks.py\n@@ -1 +1 @@\n-a\n+b\n"


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(tmp_path, database_url=migrated_database_url)


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def finished_run(engine: AsyncEngine, settings: Settings) -> tuple[RunRecord, dict[str, int]]:
    run = await scanned_claim(engine, settings)
    baseline = SandboxReport(
        status=BaselineStatus.PASSED, python="3.13", image_id="sha256:x", container="c", total=2, passed=2
    )
    await checkpoint_baseline(engine, run, settings, baseline)
    store = agent_store(engine, run, settings)
    records = ranked_records()
    seqs = await store.save_hypotheses(records, verify_summary())
    chunk_seq, total_seq = seqs[records[0].fingerprint], seqs[records[1].fingerprint]
    await store.save_verdict(chunk_verdict(chunk_seq))
    await store.save_verdict(
        Verdict(seq=total_seq, status=FindingStatus.REJECTED, reason=RejectReason.UNEXPECTED_FAILURE, attempts=1)
    )
    await store.save_fix(chunk_fix(chunk_seq, diff=DIFF, warnings=[]))
    summary = AgentSummary(phase=AgentPhase.DONE, hypotheses=2, selected=2, confirmed=1, rejected=1, fixed=1)
    await store.save_summary(summary)
    async with transaction(engine, settings) as conn:
        done = await complete_run(conn, run.id, run.lease_token, 1, "h" * 16)
    assert done is not None
    return done, {"chunk": chunk_seq, "total": total_seq}


async def test_the_report_of_a_done_run_as_json(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run, seqs = await finished_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/report")

    assert response.status_code == 200
    body = response.json()
    assert body["counts"] == {"fixed": 1, "confirmed_not_fixed": 0, "rejected": 1, "unverified": 25, "flagged_fixes": 0}
    [bug] = body["fixed"]
    assert (bug["seq"], bug["function"], bug["observed"]) == (seqs["chunk"], "chunk", "[[1, 2], [3, 4]]")
    assert bug["evidence"][0]["cited_text"] == "no item is ever dropped."
    assert bug["fix"]["status"] == "fixed" and bug["fix"]["diff"] == DIFF and bug["fix"]["suite"]["ok"] is True
    assert [item["seq"] for item in body["rejected"]] == [seqs["total"]]
    assert body["rejected"][0]["reason"] == "unexpected_failure"
    assert all(item["source"] == "scanner" for item in body["unverified"])
    assert body["baseline"]["passed"] == 2 and body["agent"]["fixed"] == 1
    assert (body["commit_sha"], body["bugproof_version"]) == (run.commit_sha, "0.10.0")


async def test_the_report_as_markdown(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run, _ = await finished_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/report", params={"format": "markdown"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    text = response.text
    assert text.startswith("# BugProof report\n")
    for heading in ("## Summary", "## Confirmed and fixed", "## Rejected hypotheses", "## Unverified suggestions"):
        assert heading in text
    assert "```diff\n--- a/seeded/chunks.py" in text


async def test_no_report_until_the_run_is_done(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    async with transaction(db_engine, settings) as conn:
        queued = await insert_run(conn, uuid4(), "a/q", "https://github.com/a/q", "main", "f" * 40)
    running = await claim_one(db_engine, settings, "w")
    assert running is not None and running.id == queued.id

    busy = await api.get(f"/runs/{running.id}/report")
    async with transaction(db_engine, settings) as conn:
        await fail_run(conn, running.id, running.lease_token, "sandbox_failed", "boom")
    failed = await api.get(f"/runs/{running.id}/report", params={"format": "markdown"})
    missing = await api.get(f"/runs/{uuid4()}/report")

    assert busy.status_code == 409
    assert busy.json()["error"]["code"] == "report_not_ready"
    assert busy.json()["error"]["details"] == {"run_id": str(running.id), "status": "running"}
    assert (failed.status_code, failed.json()["error"]["details"]["status"]) == (409, "failed")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "run_not_found")


async def test_an_unknown_format_is_a_validation_error(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run, _ = await finished_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/report", params={"format": "html"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_a_confirmed_bug_without_a_fix_is_reported_as_not_fixed(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await scanned_claim(db_engine, settings)
    store = agent_store(db_engine, run, settings)
    records = ranked_records()
    seq = (await store.save_hypotheses(records, verify_summary()))[records[0].fingerprint]
    await store.save_verdict(chunk_verdict(seq))
    await store.save_fix(FixResult(seq=seq, status=FixStatus.FAILED, attempts=3, suite=SuiteCheck(ok=False)))
    await store.save_summary(AgentSummary(phase=AgentPhase.DONE, confirmed=1, fix_failed=1))
    async with transaction(db_engine, settings) as conn:
        await complete_run(conn, run.id, run.lease_token, 1, "h" * 16)

    body = (await api.get(f"/runs/{run.id}/report")).json()
    text = (await api.get(f"/runs/{run.id}/report", params={"format": "markdown"})).text

    assert body["fixed"] == [] and [bug["fix"]["status"] for bug in body["confirmed"]] == ["failed"]
    assert "## Confirmed, not fixed" in text and "none accepted after 3 attempt(s)" in text
