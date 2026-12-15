from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.controller import prepare_hypotheses, select_for_verification
from app.agent.model import (
    AgentPhase,
    AgentSummary,
    BugHypothesis,
    CitedEvidence,
    CodeEdit,
    FailureKind,
    FixReason,
    FixResult,
    FixStatus,
    HypothesisRecord,
    RejectReason,
    ReproCheck,
    SuiteCheck,
    Verdict,
)
from app.agent.repository import finding_evidence, finding_fixes, load_agent_progress
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.main import lifespan
from app.runs.model import EventType, FindingStatus, RunRecord
from app.runs.repository import findings, insert_run, list_events
from app.worker.controller import agent_store, checkpoint_scan, claim_one
from tests.agent.fakes import CHUNK_HYPOTHESIS, CHUNK_REPRO, WRONG_EXPECTATION_HYPOTHESIS, agent_settings, seeded_map
from tests.auth.helpers import act_as_admin
from tests.repos.github_fakes import build_settings
from tests.runs.test_run_findings import planted_findings
from tests.scanners.fakes import scan_report_of

SHA = "e" * 40
SCAN_COUNT = 25


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(tmp_path, database_url=migrated_database_url)


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def scanned_claim(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        await insert_run(conn, uuid4(), "a/b", "https://github.com/a/b", "main", SHA)
    claimed = await claim_one(engine, settings, "w")
    assert claimed is not None
    await checkpoint_scan(engine, claimed, settings, scan_report_of(planted_findings()))
    return claimed


def ranked_records() -> list[HypothesisRecord]:
    found = [BugHypothesis.model_validate(item) for item in (CHUNK_HYPOTHESIS, WRONG_EXPECTATION_HYPOTHESIS)]
    records, _ = prepare_hypotheses(found, seeded_map(agent_settings()), 8)
    select_for_verification(records, [0, 1], 1)
    return records


def verify_summary() -> AgentSummary:
    return AgentSummary(phase=AgentPhase.VERIFY, hypotheses=2, selected=1, unverified=1)


def chunk_verdict(seq: int) -> Verdict:
    return Verdict(
        seq=seq,
        status=FindingStatus.CONFIRMED,
        attempts=1,
        repro_test=CHUNK_REPRO,
        verify_output="AssertionError: BUGPROOF_ACTUAL=[[1, 2], [3, 4]]",
        failure=ReproCheck(kind=FailureKind.ASSERTION, actual="[[1, 2], [3, 4]]", confirmed=True),
        evidence=[
            CitedEvidence(
                kind="docstring",
                file="seeded/chunks.py",
                line=4,
                explanation="no item is dropped",
                cited_text="no item is ever dropped.",
            )
        ],
    )


async def event_types(engine: AsyncEngine, settings: Settings, run: RunRecord) -> list[EventType]:
    async with transaction(engine, settings) as conn:
        return [event.type for event in await list_events(conn, run.id, 0, 200)]


async def agent_rows(engine: AsyncEngine, settings: Settings, run: RunRecord) -> int:
    async with transaction(engine, settings) as conn:
        query = (
            select(func.count()).select_from(findings).where(findings.c.run_id == run.id, findings.c.source == "agent")
        )
        return (await conn.execute(query)).scalar_one()


async def test_hypotheses_get_seqs_after_the_scan_findings(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)
    store = agent_store(db_engine, run, settings)
    records = ranked_records()

    seqs = await store.save_hypotheses(records, verify_summary())

    assert sorted(seqs.values()) == [SCAN_COUNT + 1, SCAN_COUNT + 2]
    assert seqs[records[0].fingerprint] == SCAN_COUNT + 1
    assert EventType.HYPOTHESES_READY in await event_types(db_engine, settings, run)
    async with transaction(db_engine, settings) as conn:
        summary, loaded = await load_agent_progress(conn, run.id)
    assert summary == verify_summary()
    assert [(record.seq, record.selected, record.status) for record in loaded] == [
        (SCAN_COUNT + 1, True, FindingStatus.UNVERIFIED),
        (SCAN_COUNT + 2, False, FindingStatus.UNVERIFIED),
    ]
    assert [record.hypothesis for record in loaded] == [record.hypothesis for record in records]


async def test_storing_hypotheses_twice_keeps_one_copy(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)
    store = agent_store(db_engine, run, settings)

    first = await store.save_hypotheses(ranked_records(), verify_summary())
    second = await store.save_hypotheses(ranked_records(), verify_summary())

    assert first == second
    assert await agent_rows(db_engine, settings, run) == 2


async def test_verdict_round_trip(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)
    store = agent_store(db_engine, run, settings)
    seqs = await store.save_hypotheses(ranked_records(), verify_summary())
    chunk_seq = min(seqs.values())

    await store.save_verdict(chunk_verdict(chunk_seq))
    await store.save_summary(AgentSummary(phase=AgentPhase.DONE, hypotheses=2, selected=1, confirmed=1))

    async with transaction(db_engine, settings) as conn:
        summary, loaded = await load_agent_progress(conn, run.id)
    assert summary is not None and summary.phase == AgentPhase.DONE
    assert loaded[0].status == FindingStatus.CONFIRMED
    types = await event_types(db_engine, settings, run)
    assert EventType.FINDING_VERIFIED in types and types[-1] == EventType.AGENT_FINISHED

    detail = (await api.get(f"/runs/{run.id}/findings/{chunk_seq}")).json()
    assert (detail["source"], detail["status"], detail["title"]) == ("agent", "confirmed", CHUNK_HYPOTHESIS["claim"])
    evidence = detail["evidence"]
    assert evidence["repro_test"] == CHUNK_REPRO and evidence["verify_attempts"] == 1
    assert evidence["cited_evidence"][0]["cited_text"] == "no item is ever dropped."
    assert evidence["failure"]["actual"] == "[[1, 2], [3, 4]]"
    assert evidence["hypothesis"]["evidence"][0]["line"] == 4
    assert detail["details"]["predicted_actual"] == {"kind": "returns", "value": "[[1, 2], [3, 4]]"}

    confirmed = (await api.get(f"/runs/{run.id}/findings", params={"status": "confirmed"})).json()
    assert [item["seq"] for item in confirmed["items"]] == [chunk_seq]
    assert confirmed["agent_summary"]["confirmed"] == 1
    agent_only = (await api.get(f"/runs/{run.id}/findings", params={"source": "agent"})).json()
    assert [item["seq"] for item in agent_only["items"]] == sorted(seqs.values())
    scanner_only = (await api.get(f"/runs/{run.id}/findings", params={"source": "scanner", "limit": 100})).json()
    assert len(scanner_only["items"]) == SCAN_COUNT
    run_body = (await api.get(f"/runs/{run.id}")).json()
    assert run_body["agent_summary"]["phase"] == "done"


async def test_rejected_verdict_keeps_its_reason(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)
    store = agent_store(db_engine, run, settings)
    seq = min((await store.save_hypotheses(ranked_records(), verify_summary())).values())

    await store.save_verdict(Verdict(seq=seq, status=FindingStatus.REJECTED, reason=RejectReason.FLAKY, attempts=1))

    async with transaction(db_engine, settings) as conn:
        _, loaded = await load_agent_progress(conn, run.id)
    assert (loaded[0].status, loaded[0].reason) == (FindingStatus.REJECTED, RejectReason.FLAKY)


async def test_scanner_finding_detail_has_no_evidence(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await scanned_claim(db_engine, settings)

    detail = (await api.get(f"/runs/{run.id}/findings/1")).json()

    assert detail["source"] == "scanner" and detail["evidence"] is None


async def test_missing_finding_is_404(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/findings/999")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "finding_not_found"
    assert (await api.get(f"/runs/{run.id}/findings/0")).status_code == 422
    assert (await api.get(f"/runs/{uuid4()}/findings/1")).status_code == 404


async def test_lost_lease_stores_nothing(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)
    stale = agent_store(db_engine, run.model_copy(update={"lease_token": uuid4()}), settings)

    with pytest.raises(AppError) as caught:
        await stale.save_hypotheses(ranked_records(), verify_summary())
    with pytest.raises(AppError) as summary_caught:
        await stale.save_summary(AgentSummary(phase=AgentPhase.DONE))

    assert caught.value.code == summary_caught.value.code == ErrorCode.LEASE_LOST
    assert await agent_rows(db_engine, settings, run) == 0
    async with transaction(db_engine, settings) as conn:
        summary, loaded = await load_agent_progress(conn, run.id)
    assert (summary, loaded) == (None, [])


async def test_lost_lease_stores_no_verdict(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await scanned_claim(db_engine, settings)
    seq = min(
        (await agent_store(db_engine, run, settings).save_hypotheses(ranked_records(), verify_summary())).values()
    )
    stale = agent_store(db_engine, run.model_copy(update={"lease_token": uuid4()}), settings)

    with pytest.raises(AppError):
        await stale.save_verdict(chunk_verdict(seq))

    async with transaction(db_engine, settings) as conn:
        _, loaded = await load_agent_progress(conn, run.id)
    assert loaded[0].status == FindingStatus.UNVERIFIED


@pytest.mark.parametrize("values", [{"rank": 0}, {"verify_attempts": -1}])
async def test_evidence_checks(db_engine: AsyncEngine, settings: Settings, values: dict) -> None:
    run = await scanned_claim(db_engine, settings)
    seq = min(
        (await agent_store(db_engine, run, settings).save_hypotheses(ranked_records(), verify_summary())).values()
    )
    async with transaction(db_engine, settings) as conn:
        finding_id = (
            await conn.execute(select(findings.c.id).where(findings.c.run_id == run.id, findings.c.seq == seq))
        ).scalar_one()
        await conn.execute(finding_evidence.delete().where(finding_evidence.c.finding_id == finding_id))

    with pytest.raises(IntegrityError):
        async with transaction(db_engine, settings) as conn:
            await conn.execute(
                insert(finding_evidence).values(finding_id=finding_id, run_id=run.id, hypothesis={}, **values)
            )


def chunk_fix(seq: int, **changes: object) -> FixResult:
    fields: dict = {
        "seq": seq,
        "status": FixStatus.FIXED,
        "attempts": 2,
        "edits": [CodeEdit(file="seeded/chunks.py", search="len(items) - size + 1", replace="len(items)")],
        "diff": "--- a/seeded/chunks.py\n+++ b/seeded/chunks.py\n",
        "rationale": "the range stopped early",
        "suite": SuiteCheck(ok=True, total=2, passed=2, baseline_passed=2),
        "warnings": ["seeded/chunks.py: adds the repro test's value [[1, 2], [3, 4], [5]] as a literal"],
    }
    return FixResult(**{**fields, **changes})


async def confirmed_claim(engine: AsyncEngine, settings: Settings) -> tuple[RunRecord, int]:
    run = await scanned_claim(engine, settings)
    store = agent_store(engine, run, settings)
    seq = min((await store.save_hypotheses(ranked_records(), verify_summary())).values())
    await store.save_verdict(chunk_verdict(seq))
    return run, seq


async def test_fix_round_trip(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run, seq = await confirmed_claim(db_engine, settings)
    fix = chunk_fix(seq)

    await agent_store(db_engine, run, settings).save_fix(fix)

    async with transaction(db_engine, settings) as conn:
        _, loaded = await load_agent_progress(conn, run.id)
        events = await list_events(conn, run.id, 0, 200)
    assert (loaded[0].status, loaded[0].fix) == (FindingStatus.FIXED, fix)
    assert loaded[0].repro_test == CHUNK_REPRO and "BUGPROOF_ACTUAL" in (loaded[0].verify_output or "")
    assert events[-1].type == EventType.FINDING_FIXED
    assert events[-1].data == {"seq": seq, "status": "fixed", "reason": None, "attempts": 2, "flagged": True}
    detail = (await api.get(f"/runs/{run.id}/findings/{seq}")).json()
    assert detail["status"] == "fixed" and detail["fix"]["status"] == "fixed"
    assert detail["fix"]["edits"][0]["replace"] == "len(items)" and detail["fix"]["suite"]["ok"] is True
    assert detail["fix"]["warnings"] == fix.warnings
    fixed = (await api.get(f"/runs/{run.id}/findings", params={"status": "fixed"})).json()
    assert [item["seq"] for item in fixed["items"]] == [seq]
    scanner = (await api.get(f"/runs/{run.id}/findings/1")).json()
    assert scanner["fix"] is None


async def test_a_failed_fix_keeps_the_finding_confirmed_and_a_retry_replaces_it(
    db_engine: AsyncEngine, settings: Settings
) -> None:
    run, seq = await confirmed_claim(db_engine, settings)
    store = agent_store(db_engine, run, settings)
    failed = FixResult(seq=seq, status=FixStatus.FAILED, reason=FixReason.REGRESSION, attempts=3, output="t::a")

    await store.save_fix(failed)
    async with transaction(db_engine, settings) as conn:
        _, after_failure = await load_agent_progress(conn, run.id)
    await store.save_fix(chunk_fix(seq))
    async with transaction(db_engine, settings) as conn:
        _, after_retry = await load_agent_progress(conn, run.id)
        rows = (await conn.execute(select(func.count()).select_from(finding_fixes))).scalar_one()

    assert (after_failure[0].status, after_failure[0].fix) == (FindingStatus.CONFIRMED, failed)
    assert after_retry[0].status == FindingStatus.FIXED and after_retry[0].fix == chunk_fix(seq)
    assert rows == 1


async def test_lost_lease_stores_no_fix(db_engine: AsyncEngine, settings: Settings) -> None:
    run, seq = await confirmed_claim(db_engine, settings)
    stale = agent_store(db_engine, run.model_copy(update={"lease_token": uuid4()}), settings)

    with pytest.raises(AppError) as caught:
        await stale.save_fix(chunk_fix(seq))

    assert caught.value.code == ErrorCode.LEASE_LOST
    async with transaction(db_engine, settings) as conn:
        _, loaded = await load_agent_progress(conn, run.id)
    assert (loaded[0].status, loaded[0].fix) == (FindingStatus.CONFIRMED, None)


@pytest.mark.parametrize("values", [{"status": "maybe"}, {"status": "fixed", "attempts": -1}])
async def test_fix_checks(db_engine: AsyncEngine, settings: Settings, values: dict) -> None:
    run, seq = await confirmed_claim(db_engine, settings)
    async with transaction(db_engine, settings) as conn:
        finding_id = (
            await conn.execute(select(findings.c.id).where(findings.c.run_id == run.id, findings.c.seq == seq))
        ).scalar_one()

    with pytest.raises(IntegrityError):
        async with transaction(db_engine, settings) as conn:
            await conn.execute(insert(finding_fixes).values(finding_id=finding_id, run_id=run.id, **values))
