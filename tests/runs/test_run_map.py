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
from app.repomap.controller import dump_repo_map, map_config_hash, map_repo
from app.repomap.model import REPO_MAP_SCHEMA_VERSION
from app.repomap.repository import store_map
from app.runs.model import RunRecord
from app.runs.repository import claim_next_run, complete_run, insert_run
from tests.auth.helpers import act_as_admin
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import build_settings

FIXTURE_REPO = Path(__file__).resolve().parents[1] / "repomap" / "fixtures" / "sample_repo"
SHA = "d" * 40


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return build_settings(tmp_path, database_url=migrated_database_url, map_api_max_budget=5000)


@pytest.fixture
async def api(app: FastAPI, db_engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncClient]:
    await act_as_admin(app, db_engine, settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def queued_run(engine: AsyncEngine, settings: Settings) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), "a/b", "https://github.com/a/b", "main", SHA)


async def done_run(
    engine: AsyncEngine, settings: Settings, schema_version: int = REPO_MAP_SCHEMA_VERSION, store: bool = True
) -> RunRecord:
    run = await queued_run(engine, settings)
    config_hash = map_config_hash(settings)
    repo_map = await map_repo(FIXTURE_REPO, settings)
    async with transaction(engine, settings) as conn:
        claimed = await claim_next_run(conn, "w", 60)
        if store:
            await store_map(conn, SHA, REPO_MAP_SCHEMA_VERSION, config_hash, dump_repo_map(repo_map))
        await complete_run(conn, claimed.id, claimed.lease_token, schema_version, config_hash)
    return run


async def test_map_of_a_done_run(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await done_run(db_engine, settings)

    response = await api.get(f"/runs/{run.id}/map")

    assert response.status_code == 200
    body = response.json()
    assert (body["run_id"], body["commit_sha"], body["schema_version"]) == (str(run.id), SHA, 1)
    assert body["budget"] == settings.repomap_token_budget
    assert body["rendered"].startswith("# Repo map:")
    assert 0 < body["estimated_tokens"] <= body["budget"]
    assert body["map"]["stats"]["parsed_files"] > 0


async def test_budget_changes_the_rendering(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await done_run(db_engine, settings)

    small = (await api.get(f"/runs/{run.id}/map", params={"budget": 120})).json()
    large = (await api.get(f"/runs/{run.id}/map", params={"budget": 5000})).json()

    assert small["estimated_tokens"] <= 120 < large["estimated_tokens"]
    assert small["map"] == large["map"]


@pytest.mark.parametrize("budget", [-1, 5001])
async def test_budget_outside_the_limits_is_422(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings, budget: int
) -> None:
    run = await done_run(db_engine, settings)
    assert_error_shape(await api.get(f"/runs/{run.id}/map", params={"budget": budget}), 422, "validation_error")


async def test_queued_run_has_no_map_yet(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await queued_run(db_engine, settings)

    error = assert_error_shape(await api.get(f"/runs/{run.id}/map"), 409, "map_not_ready")

    assert error["details"]["status"] == "queued"


async def test_unknown_run_is_404(api: AsyncClient) -> None:
    assert_error_shape(await api.get(f"/runs/{uuid4()}/map"), 404, "run_not_found")


async def test_map_with_an_old_schema_is_not_served(
    api: AsyncClient, db_engine: AsyncEngine, settings: Settings
) -> None:
    run = await done_run(db_engine, settings, schema_version=REPO_MAP_SCHEMA_VERSION + 1)

    error = assert_error_shape(await api.get(f"/runs/{run.id}/map"), 409, "map_not_ready")

    assert error["details"]["reason"] == "schema_outdated"


async def test_missing_cache_row_is_409(api: AsyncClient, db_engine: AsyncEngine, settings: Settings) -> None:
    run = await done_run(db_engine, settings, store=False)

    error = assert_error_shape(await api.get(f"/runs/{run.id}/map"), 409, "map_not_ready")

    assert error["details"]["reason"] == "map_missing"
