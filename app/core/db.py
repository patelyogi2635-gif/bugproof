import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path
from typing import Annotated

import asyncpg
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Depends, Request
from sqlalchemy import MetaData, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
DB_NOT_CONFIGURED_MESSAGE = "Database not configured: set BUGPROOF_DATABASE_URL"
DB_UNAVAILABLE_MESSAGE = "Database unavailable, try again later"
REASON_NOT_CONFIGURED = "database_url_not_set"
REASON_CONNECT_FAILED = "connect_failed"
REASON_POOL_EXHAUSTED = "pool_exhausted"
REASON_QUERY_TIMEOUT = "query_timeout"
REASON_QUERY_FAILED = "connection_lost"

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)

CONNECT_ERRORS: tuple[type[BaseException], ...] = (
    sa_exc.TimeoutError,
    sa_exc.OperationalError,
    sa_exc.InterfaceError,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    TimeoutError,
    OSError,
)
QUERY_ERRORS: tuple[type[BaseException], ...] = (sa_exc.OperationalError, sa_exc.InterfaceError)


def load_all_tables() -> MetaData:
    """Import every feature repository so its tables are registered on the shared metadata.

    Tables live next to the feature that owns them, so code that needs all of them (Alembic, the drift test,
    the test database reset) calls this first.

    Returns:
        The shared MetaData with every table.
    """
    import_module("app.auth.repository")
    import_module("app.runs.repository")
    import_module("app.repomap.repository")
    import_module("app.sandbox.repository")
    import_module("app.llm.repository")
    import_module("app.agent.repository")
    import_module("app.publish.repository")
    return metadata


def require_database_url(settings: Settings) -> str:
    """Return the configured database URL, or fail with a clear error when it is missing.

    Args:
        settings: Application settings.

    Returns:
        The database URL as plain text. Never log it: it contains the password.

    Raises:
        AppError: DB_UNAVAILABLE with reason ``database_url_not_set`` when no URL is configured.
    """
    if settings.database_url is None:
        raise AppError(ErrorCode.DB_UNAVAILABLE, DB_NOT_CONFIGURED_MESSAGE, {"reason": REASON_NOT_CONFIGURED})
    return settings.database_url.get_secret_value()


def build_engine(settings: Settings, url: str | None = None) -> AsyncEngine:
    """Create the async engine and its connection pool. No connection is opened until first use.

    Server-side ``statement_timeout`` and ``idle_in_transaction_session_timeout`` stop one slow query or
    forgotten transaction from holding a pooled connection forever. ``hide_parameters`` keeps bound values
    (user input, repo text) out of exception messages and logs.

    Args:
        settings: Application settings (``db_*`` pool and timeout values).
        url: Database URL to use instead of ``settings.database_url``, for example the test database.

    Returns:
        A new AsyncEngine. The caller owns it and must ``await engine.dispose()``.

    Raises:
        AppError: DB_UNAVAILABLE when no URL is given and none is configured.
    """
    return create_async_engine(
        url or require_database_url(settings),
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        pool_recycle=settings.db_pool_recycle_s,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "timeout": settings.db_connect_timeout_s,
            "command_timeout": settings.db_statement_timeout_ms / 1000 + 1,
            "server_settings": {
                "application_name": settings.app_name.lower(),
                "statement_timeout": str(settings.db_statement_timeout_ms),
                "idle_in_transaction_session_timeout": str(settings.db_idle_in_transaction_timeout_ms),
            },
        },
    )


def classify_db_error(exc: BaseException, connecting: bool) -> str:
    """Name the kind of database failure for error details and logs.

    Args:
        exc: Exception raised by SQLAlchemy, asyncpg or the socket layer.
        connecting: True when the failure happened while taking a connection from the pool.

    Returns:
        One of the ``REASON_*`` values.
    """
    if isinstance(exc, sa_exc.TimeoutError):
        return REASON_POOL_EXHAUSTED
    driver_error = getattr(exc, "orig", None)
    if isinstance(getattr(driver_error, "__cause__", None), asyncpg.QueryCanceledError):
        return REASON_QUERY_TIMEOUT
    return REASON_CONNECT_FAILED if connecting else REASON_QUERY_FAILED


def db_unavailable(exc: BaseException, connecting: bool, settings: Settings) -> AppError:
    """Turn a database failure into the AppError clients and the worker see.

    Args:
        exc: Original exception.
        connecting: True when the failure happened while taking a connection.
        settings: Application settings (``db_unavailable_retry_after_s``).

    Returns:
        AppError DB_UNAVAILABLE with ``reason`` and ``retry_after_s`` details.
    """
    reason = classify_db_error(exc, connecting)
    logger.warning("db_unavailable", extra={"reason": reason, "exc_type": type(exc).__name__})
    return AppError(
        ErrorCode.DB_UNAVAILABLE,
        DB_UNAVAILABLE_MESSAGE,
        {"reason": reason, "retry_after_s": settings.db_unavailable_retry_after_s},
    )


@asynccontextmanager
async def transaction(engine: AsyncEngine, settings: Settings) -> AsyncIterator[AsyncConnection]:
    """Run one unit of work in a single transaction: commit on normal exit, roll back on any exception.

    Connection failures are mapped to AppError only around the pool checkout and for SQLAlchemy errors
    raised inside the block, so an unrelated ``OSError`` in caller code is never mislabeled. Keep the block
    short and never await network calls (GitHub, LLM) inside it: the connection stays checked out until it ends.

    Args:
        engine: Shared engine.
        settings: Application settings.

    Yields:
        Connection with an open transaction.

    Raises:
        AppError: DB_UNAVAILABLE when the database cannot be reached, the pool is exhausted,
            a statement times out or the connection drops.
    """
    connection = engine.connect()
    try:
        await connection.start()
    except CONNECT_ERRORS as exc:
        raise db_unavailable(exc, True, settings) from exc
    try:
        async with connection.begin():
            yield connection
    except QUERY_ERRORS as exc:
        raise db_unavailable(exc, False, settings) from exc
    finally:
        await connection.close()


def get_engine(request: Request) -> AsyncEngine:
    """Return the shared engine created at startup.

    Args:
        request: Incoming request.

    Returns:
        Shared AsyncEngine.

    Raises:
        AppError: DB_UNAVAILABLE with reason ``database_url_not_set`` when the app started without a database.
    """
    engine: AsyncEngine | None = getattr(request.app.state, "engine", None)
    if engine is None:
        raise AppError(ErrorCode.DB_UNAVAILABLE, DB_NOT_CONFIGURED_MESSAGE, {"reason": REASON_NOT_CONFIGURED})
    return engine


EngineDep = Annotated[AsyncEngine, Depends(get_engine)]


def build_alembic_config(url: str | None = None) -> Config:
    """Build an Alembic config that works from any working directory.

    Args:
        url: Database URL for ``migrations/env.py``; when None, env.py reads it from Settings.

    Returns:
        Alembic Config pointing at the ``migrations`` folder.
    """
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    if url is not None:
        config.attributes["database_url"] = url
    return config


async def read_schema_revision(conn: AsyncConnection) -> str | None:
    """Read the migration revision the database is at.

    Args:
        conn: Open connection.

    Returns:
        The revision in ``alembic_version``, or None when the database was never migrated.
    """
    exists = (await conn.execute(text("SELECT to_regclass('public.alembic_version')"))).scalar_one()
    if exists is None:
        return None
    return (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()


async def check_ready(engine: AsyncEngine, expected_head: str | None, settings: Settings) -> str | None:
    """Check that the database answers in time and its schema matches the migrations shipped with this code.

    Args:
        engine: Shared engine.
        expected_head: Head revision of the deployed code, from ``migration_head()``.
        settings: Application settings (``db_ready_timeout_s``).

    Returns:
        The database's current revision.

    Raises:
        AppError: DB_UNAVAILABLE when the database cannot be reached within the timeout;
            SCHEMA_OUTDATED when the revision differs from ``expected_head`` (run ``alembic upgrade head``).
    """
    try:
        async with asyncio.timeout(settings.db_ready_timeout_s):
            async with transaction(engine, settings) as conn:
                revision = await read_schema_revision(conn)
    except TimeoutError as exc:
        raise db_unavailable(exc, True, settings) from exc
    if revision != expected_head:
        raise AppError(
            ErrorCode.SCHEMA_OUTDATED,
            "Database schema does not match this version; run the migrations",
            {"current": revision, "expected": expected_head},
        )
    return revision


def migration_head() -> str | None:
    """Read the newest migration revision shipped with this code.

    Returns:
        The head revision ID, or None when there are no migrations.
    """
    return ScriptDirectory.from_config(build_alembic_config()).get_current_head()
