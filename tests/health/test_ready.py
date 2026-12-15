from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.model import CurrentUser
from app.auth.routers import get_current_user
from app.core.config import Settings
from app.core.db import migration_head
from app.main import create_app, lifespan
from app.repos.routers import get_github_client
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import REPO_URL, fake_github_client, happy_routes, scripted_handler

UNREACHABLE_URL = "postgresql+asyncpg://bugproof:pw@127.0.0.1:1/bugproof"


@pytest.fixture
async def down_api(tmp_path: Path) -> AsyncIterator[AsyncClient]:
    settings = Settings(
        _env_file=None,
        workspace_root=tmp_path / "workspaces",
        database_url=UNREACHABLE_URL,
        db_connect_timeout_s=0.5,
        db_ready_timeout_s=1.5,
        db_unavailable_retry_after_s=4,
    )
    app = create_app(settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_ready_without_database_url_says_what_to_set(client: AsyncClient) -> None:
    response = await client.get("/health/ready")

    error = assert_error_shape(response, 503, "db_unavailable")
    assert "BUGPROOF_DATABASE_URL" in error["message"]
    assert error["details"] == {"reason": "database_url_not_set"}


async def test_create_run_without_database_never_calls_github(
    app: FastAPI, client: AsyncClient, settings: Settings
) -> None:
    calls: list[httpx.Request] = []
    async with fake_github_client(settings, scripted_handler(happy_routes(), calls)) as github_client:
        app.dependency_overrides[get_github_client] = lambda: github_client
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            id=uuid4(), github_id=1, login="visitor", csrf_token="t" * 43
        )
        response = await client.post("/runs", json={"repo_url": REPO_URL})
    app.dependency_overrides.clear()

    assert_error_shape(response, 503, "db_unavailable")
    assert calls == []


async def test_ready_with_unreachable_database_is_503_with_retry_after(down_api: AsyncClient) -> None:
    response = await down_api.get("/health/ready")

    error = assert_error_shape(response, 503, "db_unavailable")
    assert error["details"]["reason"] == "connect_failed"
    assert response.headers["retry-after"] == "4"
    assert "pw@" not in response.text


async def test_liveness_stays_up_when_database_is_down(down_api: AsyncClient) -> None:
    response = await down_api.get("/health")

    assert response.status_code == 200


async def test_lifespan_without_database_url_starts_without_engine(app: FastAPI) -> None:
    async with lifespan(app):
        assert app.state.engine is None
        assert app.state.migration_head == migration_head()


async def test_lifespan_builds_and_disposes_engine(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, workspace_root=tmp_path / "w", database_url=UNREACHABLE_URL))
    async with lifespan(app):
        engine = app.state.engine
        assert isinstance(engine, AsyncEngine)
    assert engine.pool.checkedout() == 0
