import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.logging import get_request_id
from app.main import create_app

SECRET_EXCEPTION_TEXT = "secret-internal-detail"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--update-golden",
        action="store_true",
        default=False,
        help="Rewrite golden files from the current output instead of comparing against them.",
    )


@pytest.fixture
def update_golden(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--update-golden"))


class EchoBody(BaseModel):
    name: str = Field(min_length=3)
    count: int


def build_test_router() -> APIRouter:
    """Build routes that exist only in tests, to trigger each kind of error.

    Returns:
        Router mounted at /_test.
    """
    router = APIRouter()

    @router.get("/app-error")
    async def raise_client_app_error() -> None:
        raise AppError(ErrorCode.REPO_NOT_FOUND, "Repository not found: a/b", {"repo": "a/b"})

    @router.get("/upstream-error")
    async def raise_server_app_error() -> None:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub API request failed")

    @router.get("/http-exception")
    async def raise_legacy_http_exception() -> None:
        raise HTTPException(429, "GitHub rate limit reached")

    @router.get("/boom")
    async def raise_unexpected_error() -> None:
        raise RuntimeError(SECRET_EXCEPTION_TEXT)

    @router.post("/echo")
    async def echo(body: EchoBody) -> EchoBody:
        return body

    @router.get("/request-id")
    async def read_request_id() -> dict[str, str | None]:
        await asyncio.sleep(0.01)
        return {"request_id": get_request_id()}

    @router.get("/thread-request-id")
    async def read_request_id_in_thread() -> dict[str, str | None]:
        return {"request_id": await asyncio.to_thread(get_request_id)}

    return router


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, workspace_root=tmp_path / "workspaces")


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    application = create_app(settings)
    application.include_router(build_test_router(), prefix="/_test")
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
        yield http_client
