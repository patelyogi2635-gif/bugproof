import asyncio
import os
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path

import pytest
from alembic import command
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.core.db import build_alembic_config, build_engine, load_all_tables
from app.core.errors import AppError, ErrorCode
from app.core.logging import get_request_id
from app.main import create_app
from app.sandbox.controller import check_sandbox_ready
from app.sandbox.model import SandboxInfo
from tests.sandbox.docker_helpers import small_settings

SECRET_EXCEPTION_TEXT = "secret-internal-detail"
TEST_DATABASE_URL_ENV = "BUGPROOF_TEST_DATABASE_URL"
TEST_LLM_KEY_ENVS = frozenset({"BUGPROOF_TEST_GROQ_API_KEY", "BUGPROOF_TEST_OPENROUTER_API_KEY"})
TEST_PUBLISH_ENVS = frozenset({"BUGPROOF_TEST_PUBLISH_TOKEN", "BUGPROOF_TEST_PUBLISH_REPO"})
TEST_DATABASE_SUFFIX = "_test"
DB_FIXTURE = "migrated_database_url"
DOCKER_FIXTURE = "sandbox_info"
SETTINGS_ENV_PREFIX = "BUGPROOF_"
KEPT_ENV = frozenset({TEST_DATABASE_URL_ENV}) | TEST_LLM_KEY_ENVS | TEST_PUBLISH_ENVS
PROXY_ENV = frozenset({"HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"})


def is_stray_env(name: str) -> bool:
    """Tell whether an environment variable could change how the code under test behaves.

    Args:
        name: Variable name. Compared in upper case, because Settings matches names case-insensitively and
            proxy variables exist in both cases.

    Returns:
        True for every ``BUGPROOF_*`` variable except the test database URL, and for proxy variables.
    """
    upper = name.upper()
    if upper in KEPT_ENV:
        return False
    return upper.startswith(SETTINGS_ENV_PREFIX) or upper in PROXY_ENV


def stray_env_names(environ: Mapping[str, str]) -> list[str]:
    """List the environment variables a test must not see.

    Args:
        environ: Environment to check.

    Returns:
        Names of stray variables, in the environment's order.
    """
    return [name for name in environ if is_stray_env(name)]


def isolate_environment(patch: pytest.MonkeyPatch) -> None:
    """Remove stray environment variables and stop Settings from reading ``.env``, undone when ``patch`` ends.

    Args:
        patch: MonkeyPatch whose teardown restores everything changed here.
    """
    for name in stray_env_names(os.environ):
        patch.delenv(name, raising=False)
    patch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture(scope="session", autouse=True)
def isolated_session_environment() -> Iterator[None]:
    """Isolate session fixtures too, such as the migration run, whose Alembic env.py builds its own Settings."""
    with pytest.MonkeyPatch.context() as patch:
        isolate_environment(patch)
        yield


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from the developer's shell and ``.env``, including variables set by wider fixtures."""
    isolate_environment(monkeypatch)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark tests that use the database with ``db`` and tests that use the sandbox with ``docker``, before ``-m``
    filtering runs.

    Args:
        items: Collected tests.
    """
    for item in items:
        fixtures = getattr(item, "fixturenames", ())
        if DB_FIXTURE in fixtures:
            item.add_marker(pytest.mark.db)
        if DOCKER_FIXTURE in fixtures:
            item.add_marker(pytest.mark.docker)


def read_test_database_url() -> str:
    """Read the test database URL and refuse anything that is not a dedicated test database.

    Returns:
        The test database URL.
    """
    url = os.environ.get(TEST_DATABASE_URL_ENV)
    if not url:
        pytest.fail(
            f"{TEST_DATABASE_URL_ENV} is not set. Start Postgres with 'docker compose up -d postgres' and set it, "
            'or skip database tests with -m "not db".',
            pytrace=False,
        )
    name = make_url(url).database or ""
    if not name.endswith(TEST_DATABASE_SUFFIX):
        pytest.fail(
            f"Refusing to use database '{name}': its name must end with '{TEST_DATABASE_SUFFIX}'.", pytrace=False
        )
    return url


async def reset_schema(url: str) -> None:
    """Drop and recreate the public schema so every session starts from an empty database.

    Args:
        url: Test database URL.
    """
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def migrated_database_url() -> str:
    """Empty the test database and migrate it to head once per session.

    Sync on purpose: Alembic's env.py calls ``asyncio.run``, which cannot run inside a running event loop.
    """
    url = read_test_database_url()
    asyncio.run(reset_schema(url))
    command.upgrade(build_alembic_config(url), "head")
    return url


@pytest.fixture(scope="session")
def sandbox_info(tmp_path_factory: pytest.TempPathFactory) -> SandboxInfo:
    """Check once per session that Docker, the sandbox image and the install network are ready; fail clearly if not.

    Tests that use this fixture are marked ``docker`` automatically.
    """
    settings = small_settings(tmp_path_factory.mktemp("sandbox-check"))
    try:
        return asyncio.run(check_sandbox_ready(settings))
    except AppError as exc:
        pytest.fail(
            f"Sandbox not ready ({exc.details.get('reason')}): {exc.message}. Start Docker, build the image with "
            "'docker build -t bugproof-sandbox:2 docker/sandbox', start the proxy with "
            "'docker compose up -d egress-proxy', or skip these tests with -m \"not docker\".",
            pytrace=False,
        )


@pytest.fixture
async def db_engine(migrated_database_url: str, settings: Settings) -> AsyncIterator[AsyncEngine]:
    """Give each test its own engine on a freshly emptied database.

    The engine is per test because asyncpg connections belong to one event loop, and each test has its own loop.
    """
    engine = build_engine(settings, url=migrated_database_url)
    tables = ", ".join(table.name for table in load_all_tables().sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    try:
        yield engine
    finally:
        await engine.dispose()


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
