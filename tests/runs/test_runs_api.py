import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import migration_head, transaction
from app.core.errors import AppError, ErrorCode
from app.main import lifespan
from app.repos.routers import get_github_client
from app.runs.controller import transition_run
from app.runs.model import RunStatus
from app.runs.repository import insert_run, list_events, runs
from tests.auth.helpers import act_as_admin
from tests.conftest import TEST_DATABASE_URL_ENV
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import (
    FULL_NAME,
    REPO_PATH,
    REPO_URL,
    SHA,
    TREE_PATH,
    build_settings,
    fake_github_client,
    happy_routes,
    scripted_handler,
)


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(tmp_path, database_url=migrated_database_url)


STRAY_DEDUPE_ENV = "BUGPROOF_RUN_DEDUPE_WINDOW_S"


@pytest.fixture(scope="module")
def stray_dedupe_window() -> Iterator[None]:
    """Put ``BUGPROOF_RUN_DEDUPE_WINDOW_S=0`` in the process environment the way a developer's shell would.

    Module scope on purpose: pytest sets it up before the per-test autouse isolation runs, so the test sees what
    the isolation leaves behind, not a variable that was never there.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(STRAY_DEDUPE_ENV, "0")
        yield


@pytest.fixture
def routes() -> dict[str, list[httpx.Response]]:
    return happy_routes()


@pytest.fixture
def github_calls() -> list[httpx.Request]:
    return []


@pytest.fixture
async def api(
    app: FastAPI, settings: Settings, db_engine: AsyncEngine, routes: dict, github_calls: list[httpx.Request]
) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), fake_github_client(settings, scripted_handler(routes, github_calls)) as github_client:
        app.dependency_overrides[get_github_client] = lambda: github_client
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    app.dependency_overrides.clear()


async def count_runs(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(runs))).scalar_one()


async def seed_runs(engine: AsyncEngine, settings: Settings, count: int) -> None:
    for number in range(count):
        async with transaction(engine, settings) as conn:
            await insert_run(conn, uuid4(), FULL_NAME, REPO_URL, "main", f"{number:040x}")


async def test_create_run_returns_201_with_location(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    response = await api.post("/runs", json={"repo_url": REPO_URL})

    assert response.status_code == 201
    body = response.json()
    assert (body["repo_full_name"], body["commit_sha"], body["ref"], body["status"]) == (
        FULL_NAME,
        SHA,
        "main",
        "queued",
    )
    assert body["repo_url"] == f"https://github.com/{FULL_NAME}"
    assert "event_seq" not in body
    assert response.headers["location"] == f"http://test/runs/{body['id']}"
    fetched = await api.get(f"/runs/{body['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == body
    async with transaction(db_engine, settings) as conn:
        events = await list_events(conn, UUID(body["id"]), 0, 10)
    assert [(event.seq, event.type.value, event.data) for event in events] == [
        (1, "run_created", {"commit_sha": SHA, "ref": "main"})
    ]


async def test_same_commit_is_reused_with_200(api: AsyncClient, db_engine: AsyncEngine) -> None:
    first = await api.post("/runs", json={"repo_url": REPO_URL})
    second = await api.post("/runs", json={"repo_url": REPO_URL, "ref": "main"})

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["id"] == first.json()["id"]
    assert second.headers["location"] == first.headers["location"]
    assert await count_runs(db_engine) == 1


async def test_failed_run_is_not_reused(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    first = (await api.post("/runs", json={"repo_url": REPO_URL})).json()
    await transition_run(db_engine, UUID(first["id"]), RunStatus.FAILED, settings, "clone_failed", "Clone failed")

    second = await api.post("/runs", json={"repo_url": REPO_URL})

    assert second.status_code == 201
    assert second.json()["id"] != first["id"]


async def test_zero_window_disables_reuse(api: AsyncClient, settings: Settings) -> None:
    settings.run_dedupe_window_s = 0

    responses = [await api.post("/runs", json={"repo_url": REPO_URL}) for _ in range(2)]

    assert [response.status_code for response in responses] == [201, 201]


async def test_concurrent_identical_posts_create_one_run(api: AsyncClient, db_engine: AsyncEngine) -> None:
    responses = await asyncio.gather(*(api.post("/runs", json={"repo_url": REPO_URL}) for _ in range(10)))

    assert sorted(response.status_code for response in responses) == [200] * 9 + [201]
    assert len({response.json()["id"] for response in responses}) == 1
    assert await count_runs(db_engine) == 1


async def test_github_not_found_writes_nothing(api: AsyncClient, routes: dict, db_engine: AsyncEngine) -> None:
    routes[REPO_PATH] = [httpx.Response(404, json={"message": "Not Found"})]

    response = await api.post("/runs", json={"repo_url": REPO_URL})

    assert_error_shape(response, 404, "repo_not_found")
    assert await count_runs(db_engine) == 0


async def test_invalid_repo_url_is_rejected_before_github(api: AsyncClient, github_calls: list) -> None:
    response = await api.post("/runs", json={"repo_url": "https://gitlab.com/octo/demo"})

    assert_error_shape(response, 422, "invalid_repo_url")
    assert github_calls == []


async def test_unknown_run_is_404(api: AsyncClient) -> None:
    response = await api.get(f"/runs/{uuid4()}")

    error = assert_error_shape(response, 404, "run_not_found")
    assert "run_id" in error["details"]


async def test_malformed_run_id_is_422(api: AsyncClient) -> None:
    assert_error_shape(await api.get("/runs/not-a-uuid"), 422, "validation_error")


async def test_list_pages_through_all_runs(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    await seed_runs(db_engine, settings, 25)
    seen: list[str] = []
    sizes: list[int] = []
    cursor = None
    while True:
        params = {"limit": 10} | ({"cursor": cursor} if cursor else {})
        body = (await api.get("/runs", params=params)).json()
        sizes.append(len(body["items"]))
        seen.extend(item["id"] for item in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert sizes == [10, 10, 5]
    assert len(set(seen)) == 25


async def test_list_uses_default_page_size_and_status_filter(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    settings.runs_page_default = 3
    await seed_runs(db_engine, settings, 4)
    first = (await api.get("/runs")).json()
    failed = await transition_run(db_engine, UUID(first["items"][0]["id"]), RunStatus.FAILED, settings)

    filtered = (await api.get("/runs", params={"status": "failed"})).json()

    assert len(first["items"]) == 3 and first["next_cursor"]
    assert [item["id"] for item in filtered["items"]] == [str(failed.id)]
    assert filtered["next_cursor"] is None


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": "ten"},
        {"cursor": "garbage!"},
        {"cursor": "x" * 500},
        {"status": "paused"},
    ],
)
async def test_list_rejects_bad_parameters(api: AsyncClient, params: dict) -> None:
    assert_error_shape(await api.get("/runs", params=params), 422, "validation_error")


async def test_transition_path_records_events(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run_id = UUID((await api.post("/runs", json={"repo_url": REPO_URL})).json()["id"])

    failed = await transition_run(db_engine, run_id, RunStatus.FAILED, settings, "cancelled", "Cancelled")

    assert failed.status == RunStatus.FAILED and failed.finished_at
    async with transaction(db_engine, settings) as conn:
        events = await list_events(conn, failed.id, 0, 10)
    assert [(event.seq, event.data.get("status")) for event in events] == [(1, None), (2, "failed")]
    assert events[1].data["error_code"] == "cancelled"


async def test_invalid_transition_is_409_and_unknown_run_is_404(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run_id = UUID((await api.post("/runs", json={"repo_url": REPO_URL})).json()["id"])
    await transition_run(db_engine, run_id, RunStatus.FAILED, settings)

    with pytest.raises(AppError) as invalid:
        await transition_run(db_engine, run_id, RunStatus.DONE, settings)
    with pytest.raises(AppError) as missing:
        await transition_run(db_engine, uuid4(), RunStatus.FAILED, settings)
    with pytest.raises(AppError) as start:
        await transition_run(db_engine, uuid4(), RunStatus.RUNNING, settings)

    assert invalid.value.code == ErrorCode.INVALID_RUN_TRANSITION
    assert invalid.value.details["from"] == "failed"
    assert missing.value.code == ErrorCode.RUN_NOT_FOUND
    assert start.value.code == ErrorCode.INVALID_RUN_TRANSITION


async def test_ready_when_schema_is_at_head(api: AsyncClient) -> None:
    response = await api.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok", "schema_revision": migration_head()}}


async def test_ready_reports_outdated_schema(api: AsyncClient, app: FastAPI) -> None:
    app.state.migration_head = "9999"

    error = assert_error_shape(await api.get("/health/ready"), 503, "schema_outdated")

    assert error["details"] == {"current": migration_head(), "expected": "9999"}


async def test_reused_run_skips_the_tree_listing(api: AsyncClient, github_calls: list[httpx.Request]) -> None:
    first = await api.post("/runs", json={"repo_url": REPO_URL})
    new_run_paths = [request.url.path for request in github_calls]
    github_calls.clear()

    second = await api.post("/runs", json={"repo_url": REPO_URL})

    assert (first.status_code, second.status_code) == (201, 200)
    assert len(new_run_paths) == 3 and TREE_PATH in new_run_paths
    assert len(github_calls) == 2
    assert TREE_PATH not in [request.url.path for request in github_calls]


async def test_full_queue_refuses_new_runs_with_503(
    app: FastAPI, api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    await seed_runs(db_engine, settings, 2)
    app.state.settings = settings.model_copy(update={"max_queued_runs": 2, "server_busy_retry_after_s": 7})

    response = await api.post("/runs", json={"repo_url": REPO_URL})

    error = assert_error_shape(response, 503, "server_busy")
    assert error["details"] == {"retry_after_s": 7}
    assert response.headers["retry-after"] == "7"
    assert await count_runs(db_engine) == 2


async def test_reuse_still_works_when_the_queue_is_full(
    app: FastAPI, api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    first = (await api.post("/runs", json={"repo_url": REPO_URL})).json()
    app.state.settings = settings.model_copy(update={"max_queued_runs": 1})

    again = await api.post("/runs", json={"repo_url": REPO_URL})

    assert again.status_code == 200 and again.json()["id"] == first["id"]


async def test_stray_dedupe_window_in_the_shell_does_not_disable_reuse(
    stray_dedupe_window: None, api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    assert STRAY_DEDUPE_ENV not in os.environ
    assert TEST_DATABASE_URL_ENV in os.environ
    assert settings.run_dedupe_window_s == Settings.model_fields["run_dedupe_window_s"].default > 0

    first = await api.post("/runs", json={"repo_url": REPO_URL})
    second = await api.post("/runs", json={"repo_url": REPO_URL})

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["id"] == first.json()["id"]
    assert await count_runs(db_engine) == 1
