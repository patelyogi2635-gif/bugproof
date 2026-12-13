import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.model import AgentPhase, AgentSummary
from app.core.config import Settings
from app.core.db import transaction
from app.main import create_app, lifespan
from app.publish.controller import APPROVAL_HEADER
from app.publish.model import PublicationRecord, PublicationStatus
from app.publish.repository import (
    claim_next_publication,
    get_publication,
    publications,
    save_publication_progress,
)
from app.runs.model import EventType, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run, list_events
from app.worker.controller import (
    agent_store,
    claim_one,
    claim_publication,
    execute_publication,
    finish_job,
    make_publisher,
    run_worker,
    sweep_expired_publications,
)
from app.worker.model import JobOutcome, OutcomeKind, PipelineResult
from tests.agent.test_agent_db import chunk_fix, chunk_verdict, ranked_records, verify_summary
from tests.publish.github_fake import (
    APPROVAL_TOKEN,
    BASE_SHA,
    FULL_NAME,
    PUBLISH_TOKEN,
    REPO_PATH,
    FakeGitHub,
    fake_client,
    json_reply,
    make_fix,
)

HEADERS = {APPROVAL_HEADER: APPROVAL_TOKEN}
OTHER_REPO = "octo/elsewhere"


def db_settings(tmp_path: Path, database_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "workspace_root": tmp_path / "workspaces",
        "database_url": database_url,
        "http_backoff_base_s": 0.0,
        "publish_enabled": True,
        "publish_allowed_repos": (FULL_NAME,),
        "publish_github_token": PUBLISH_TOKEN,
        "publish_approval_token": APPROVAL_TOKEN,
        "publish_write_interval_s": 0.0,
        "worker_retry_base_s": 0.0,
        **overrides,
    }
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return db_settings(tmp_path, migrated_database_url)


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def analyzed_run(
    engine: AsyncEngine, settings: Settings, repo: str = FULL_NAME, with_fix: bool = True
) -> RunRecord:
    async with transaction(engine, settings) as conn:
        await insert_run(conn, uuid4(), repo, f"https://github.com/{repo}", "main", BASE_SHA)
    run = await claim_one(engine, settings, "w")
    assert run is not None
    store = agent_store(engine, run, settings)
    records = ranked_records()
    seqs = await store.save_hypotheses(records, verify_summary())
    seq = seqs[records[0].fingerprint]
    await store.save_verdict(chunk_verdict(seq))
    if with_fix:
        await store.save_fix(chunk_fix(seq, diff=make_fix().diff, warnings=[]))
    await store.save_summary(AgentSummary(phase=AgentPhase.DONE, hypotheses=2, selected=1, confirmed=1))
    result = PipelineResult(map_schema_version=1, map_config_hash="h" * 16)
    finished = await finish_job(engine, run, settings, JobOutcome(kind=OutcomeKind.COMPLETE), result)
    assert finished is not None
    return finished


async def load_run(engine: AsyncEngine, settings: Settings, run_id: UUID) -> RunRecord:
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
    assert run is not None
    return run


async def load_publication(engine: AsyncEngine, settings: Settings, run_id: UUID) -> PublicationRecord:
    async with transaction(engine, settings) as conn:
        publication = await get_publication(conn, run_id)
    assert publication is not None
    return publication


async def events_of(engine: AsyncEngine, settings: Settings, run_id: UUID) -> list[tuple[EventType, dict]]:
    async with transaction(engine, settings) as conn:
        return [(event.type, event.data) for event in await list_events(conn, run_id, 0, 500)]


async def run_publish_job(engine: AsyncEngine, settings: Settings, github: FakeGitHub) -> Any:
    claimed = await claim_publication(engine, settings, "w")
    assert claimed is not None
    async with fake_client(github, settings) as client:
        return await execute_publication(
            engine, claimed, settings, make_publisher(client), asyncio.Event(), time.monotonic()
        )


async def test_run_with_an_accepted_fix_waits_for_approval(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings)

    assert run.status == RunStatus.AWAITING_APPROVAL and run.finished_at is not None
    assert (EventType.STATUS_CHANGED, {"status": "awaiting_approval", "fixes": 1}) in await events_of(
        db_engine, settings, run.id
    )


async def test_run_without_a_fix_is_done(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings, with_fix=False)

    assert run.status == RunStatus.DONE


async def test_run_of_a_repo_off_the_allowlist_is_done(db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings, repo=OTHER_REPO)

    assert run.status == RunStatus.DONE


async def test_run_with_publishing_disabled_is_done(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path / "w", database_url=migrated_database_url)
    run = await analyzed_run(db_engine, settings)

    assert run.status == RunStatus.DONE


@pytest.mark.parametrize("headers", [{}, {APPROVAL_HEADER: "wrong-token-0123456789"}, {APPROVAL_HEADER: ""}])
async def test_approve_without_the_right_token_is_401(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings, headers: dict[str, str]
) -> None:
    run = await analyzed_run(db_engine, settings)

    response = await api.post(f"/runs/{run.id}/approve", headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert APPROVAL_TOKEN not in response.text
    assert (await load_run(db_engine, settings, run.id)).status == RunStatus.AWAITING_APPROVAL


async def test_approve_with_the_token_queues_the_publication(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)

    response = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    assert response.status_code == 202
    body = response.json()
    assert (body["run_status"], body["status"], body["branch"], body["repo_full_name"]) == (
        "publishing",
        "queued",
        f"bugproof/{run.id}",
        FULL_NAME,
    )
    assert "lease_token" not in body
    assert (await api.get(f"/runs/{run.id}/publication")).json()["status"] == "queued"


async def test_approve_unknown_run_needs_the_token_first(api: AsyncClient, db_engine: AsyncEngine) -> None:
    missing = await api.post(f"/runs/{uuid4()}/approve")
    unknown = await api.post(f"/runs/{uuid4()}/approve", headers=HEADERS)

    assert (missing.status_code, unknown.status_code) == (401, 404)


async def test_approve_when_publishing_is_disabled_is_403(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    app = create_app(Settings(_env_file=None, workspace_root=tmp_path / "w", database_url=migrated_database_url))
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/runs/{uuid4()}/approve", headers=HEADERS)

    assert response.status_code == 403 and response.json()["error"]["code"] == "publish_disabled"


async def test_approve_a_repo_off_the_allowlist_is_403(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings, repo=OTHER_REPO)

    response = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    assert response.status_code == 403 and response.json()["error"]["code"] == "repo_not_allowed"


async def test_approve_a_done_run_is_409(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings, with_fix=False)

    response = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    assert response.status_code == 409 and response.json()["error"]["code"] == "invalid_run_transition"


async def test_approving_again_returns_the_same_publication(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)

    first = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    second = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["created_at"] == second.json()["created_at"]


async def test_ten_concurrent_approvals_queue_one_publication(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)

    responses = await asyncio.gather(*(api.post(f"/runs/{run.id}/approve", headers=HEADERS) for _ in range(10)))

    assert sorted(response.status_code for response in responses) == [200] * 9 + [202]
    async with transaction(db_engine, settings) as conn:
        count = (await conn.execute(select(func.count()).select_from(publications))).scalar_one()
    assert count == 1
    changes = [data for kind, data in await events_of(db_engine, settings, run.id) if kind == EventType.STATUS_CHANGED]
    assert changes.count({"status": "publishing", "approved": True}) == 1


async def test_reject_needs_the_token_and_ends_the_run(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)

    unauthorized = await api.post(f"/runs/{run.id}/reject")
    rejected = await api.post(f"/runs/{run.id}/reject", headers=HEADERS, json={"reason": "  not now\n@team  "})
    approve_after = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    assert unauthorized.status_code == 401
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert approve_after.status_code == 409
    assert (EventType.STATUS_CHANGED, {"status": "rejected", "reason": "not now @team"}) in await events_of(
        db_engine, settings, run.id
    )
    stored = await load_run(db_engine, settings, run.id)
    assert stored.finished_at == run.finished_at


async def test_reject_without_a_body(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings)

    response = await api.post(f"/runs/{run.id}/reject", headers=HEADERS)

    assert response.status_code == 200


async def test_publication_is_404_before_approval(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/publication")

    assert response.status_code == 404 and response.json()["error"]["code"] == "publication_not_found"


async def test_the_report_is_ready_while_waiting_for_approval(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/report?format=markdown")

    assert response.status_code == 200 and "Confirmed and fixed" in response.text


async def test_approved_run_is_published_by_the_worker(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    github = FakeGitHub()

    outcome = await run_publish_job(db_engine, settings, github)

    assert outcome == OutcomeKind.COMPLETE
    stored = await load_run(db_engine, settings, run.id)
    publication = await load_publication(db_engine, settings, run.id)
    assert stored.status == RunStatus.PUBLISHED and stored.finished_at == run.finished_at
    assert (publication.status, publication.pr_number, publication.base_branch) == (PublicationStatus.DONE, 1, "main")
    assert publication.commit_sha == github.refs[f"bugproof/{run.id}"] and publication.lease_token is None
    kinds = [kind for kind, _ in await events_of(db_engine, settings, run.id)]
    assert kinds[-3:] == [EventType.PUBLISH_STARTED, EventType.PUBLISHED, EventType.STATUS_CHANGED]
    pull = github.pulls[0]
    assert (pull["draft"], pull["base"]) == (True, "main")
    assert (await api.post(f"/runs/{run.id}/approve", headers=HEADERS)).json()["pr_number"] == 1


async def test_permanent_failure_marks_the_run_and_approving_again_retries(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    first = await load_publication(db_engine, settings, run.id)

    outcome = await run_publish_job(db_engine, settings, FakeGitHub(push=False))

    assert outcome == OutcomeKind.FAIL
    failed = await load_run(db_engine, settings, run.id)
    assert (failed.status, failed.error_code) == (RunStatus.PUBLISH_FAILED, "publish_no_access")
    assert (await load_publication(db_engine, settings, run.id)).status == PublicationStatus.FAILED

    again = await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    assert again.status_code == 202
    body = again.json()
    assert (body["status"], body["attempts"], body["error_code"], body["run_status"]) == (
        "queued",
        0,
        None,
        "publishing",
    )
    assert (await load_publication(db_engine, settings, run.id)).created_at == first.created_at
    assert (await run_publish_job(db_engine, settings, FakeGitHub())) == OutcomeKind.COMPLETE


async def test_transient_failure_requeues_the_publication(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/git/trees": [json_reply(502, {})] * 4})

    outcome = await run_publish_job(db_engine, settings, github)

    assert outcome == OutcomeKind.RETRY
    publication = await load_publication(db_engine, settings, run.id)
    assert (publication.status, publication.attempts) == (PublicationStatus.QUEUED, 1)
    assert (await load_run(db_engine, settings, run.id)).status == RunStatus.PUBLISHING


async def test_publication_writes_are_fenced(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)

    async def claim() -> PublicationRecord | None:
        async with transaction(db_engine, settings) as conn:
            return await claim_next_publication(conn, "w", 60)

    claims = [claim for claim in await asyncio.gather(*(claim() for _ in range(5))) if claim is not None]

    assert len(claims) == 1
    async with transaction(db_engine, settings) as conn:
        assert not await save_publication_progress(conn, run.id, uuid4(), {"pr_number": 9})
        assert await save_publication_progress(conn, run.id, claims[0].lease_token, {"pr_number": 9})


async def expire_publication(engine: AsyncEngine, run_id: UUID, attempts: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(publications)
            .where(publications.c.run_id == run_id)
            .values(lease_expires_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 1), attempts=attempts)
        )


async def test_sweeper_requeues_an_abandoned_publication(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    await claim_publication(db_engine, settings, "w")
    await expire_publication(db_engine, run.id, attempts=1)

    assert await sweep_expired_publications(db_engine, settings) == 1

    publication = await load_publication(db_engine, settings, run.id)
    assert (publication.status, publication.lease_token) == (PublicationStatus.QUEUED, None)
    assert (await load_run(db_engine, settings, run.id)).status == RunStatus.PUBLISHING


async def test_sweeper_fails_a_publication_out_of_attempts(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    await claim_publication(db_engine, settings, "w")
    await expire_publication(db_engine, run.id, attempts=settings.worker_max_attempts)

    await sweep_expired_publications(db_engine, settings)

    assert (await load_publication(db_engine, settings, run.id)).status == PublicationStatus.FAILED
    failed = await load_run(db_engine, settings, run.id)
    assert (failed.status, failed.error_code) == (RunStatus.PUBLISH_FAILED, "worker_lost")


async def wait_until(condition: Callable[[], Awaitable[bool]], limit_s: float = 15.0) -> None:
    deadline = time.monotonic() + limit_s
    while not await condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.05)


async def test_the_worker_loop_claims_publications(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await analyzed_run(db_engine, settings)
    await api.post(f"/runs/{run.id}/approve", headers=HEADERS)
    github = FakeGitHub()

    async def never(*args: Any) -> None:
        raise AssertionError("no run should be claimed")

    async def published() -> bool:
        return (await load_run(db_engine, settings, run.id)).status == RunStatus.PUBLISHED

    loop_settings = settings.model_copy(update={"worker_poll_interval_s": 0.05})
    stop = asyncio.Event()
    async with fake_client(github, settings) as client:
        worker = asyncio.create_task(
            run_worker(db_engine, loop_settings, stop, never, "w", publisher=make_publisher(client))
        )
        try:
            await wait_until(published)
        finally:
            stop.set()
            await worker

    assert len(github.pulls) == 1


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"branch": "main"}, "ck_publications_branch_prefix"),
        ({"commit_sha": "XYZ"}, "ck_publications_commit_sha_hex"),
        ({"status": "running"}, "ck_publications_lease_matches_status"),
        ({"status": "pending"}, "ck_publications_status_valid"),
        ({"pr_number": 0}, "ck_publications_pr_number_positive"),
    ],
)
async def test_publication_checks_reject_bad_values(
    db_engine: AsyncEngine, settings: Settings, values: dict[str, Any], constraint: str
) -> None:
    run = await analyzed_run(db_engine, settings)
    row = {"run_id": run.id, "repo_full_name": FULL_NAME, "branch": f"bugproof/{run.id}", **values}

    with pytest.raises(IntegrityError, match=constraint):
        async with db_engine.begin() as conn:
            await conn.execute(insert(publications).values(**row))
