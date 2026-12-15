from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.auth.model import CurrentUser
from app.auth.routers import get_current_user
from app.core.config import Settings
from app.repos.routers import get_github_client
from tests.core.test_errors import assert_error_shape
from tests.repos.github_fakes import (
    REPO_PATH,
    REPO_URL,
    SHA,
    build_settings,
    fake_github_client,
    happy_routes,
    scripted_handler,
)

VISITOR = CurrentUser(id=uuid4(), github_id=1, login="visitor", csrf_token="t" * 43)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


@pytest.fixture
def routes() -> dict[str, list[httpx.Response]]:
    return happy_routes()


@pytest.fixture
async def api(app: FastAPI, client: AsyncClient, settings: Settings, routes: dict) -> AsyncIterator[AsyncClient]:
    async with fake_github_client(settings, scripted_handler(routes, [])) as github_client:
        app.dependency_overrides[get_github_client] = lambda: github_client
        app.dependency_overrides[get_current_user] = lambda: VISITOR
        yield client
    app.dependency_overrides.clear()


async def test_inspect_returns_pinned_commit(api: AsyncClient) -> None:
    response = await api.post("/repos/inspect", json={"repo_url": REPO_URL})

    assert response.status_code == 200
    body = response.json()
    assert body["commit_sha"] == SHA
    assert body["warnings"] == []


async def test_inspect_reports_warnings(api: AsyncClient, routes: dict) -> None:
    routes[f"{REPO_PATH}/git/trees/{SHA}"] = [
        httpx.Response(200, json={"tree": [{"path": "app.py", "type": "blob", "size": 5}], "truncated": False})
    ]

    response = await api.post("/repos/inspect", json={"repo_url": REPO_URL})

    assert response.status_code == 200
    assert response.json()["warnings"] == ["no_test_files", "no_dependency_files"]


async def test_invalid_url_uses_standard_error_shape(api: AsyncClient) -> None:
    response = await api.post("/repos/inspect", json={"repo_url": "https://gitlab.com/a/b"})

    error = assert_error_shape(response, 422, "invalid_repo_url")
    assert error["details"] == {"field": "repo_url"}


async def test_invalid_ref_uses_standard_error_shape(api: AsyncClient) -> None:
    response = await api.post("/repos/inspect", json={"repo_url": REPO_URL, "ref": "main?x=1"})

    error = assert_error_shape(response, 422, "invalid_repo_url")
    assert error["details"] == {"field": "ref"}


async def test_missing_repo_is_404(api: AsyncClient, routes: dict) -> None:
    routes.clear()

    response = await api.post("/repos/inspect", json={"repo_url": REPO_URL})

    assert_error_shape(response, 404, "repo_not_found")


async def test_rate_limit_is_429_with_retry_after_header(api: AsyncClient, routes: dict) -> None:
    routes[REPO_PATH] = [httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"})]

    response = await api.post("/repos/inspect", json={"repo_url": REPO_URL})

    error = assert_error_shape(response, 429, "github_rate_limited")
    assert int(response.headers["retry-after"]) == error["details"]["retry_after_s"] > 0


async def test_fetch_endpoint_is_gone(api: AsyncClient) -> None:
    response = await api.post("/repos/fetch", json={"repo_url": REPO_URL})

    assert_error_shape(response, 404, "not_found")


async def test_inspect_needs_login(app: FastAPI, client: AsyncClient) -> None:
    response = await client.post("/repos/inspect", json={"repo_url": "https://github.com/octo/demo"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
