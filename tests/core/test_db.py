import asyncio
import time
from types import SimpleNamespace

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import (
    REASON_CONNECT_FAILED,
    REASON_NOT_CONFIGURED,
    REASON_POOL_EXHAUSTED,
    REASON_QUERY_TIMEOUT,
    build_engine,
    classify_db_error,
    get_engine,
    migration_head,
    require_database_url,
    transaction,
)
from app.core.errors import AppError, ErrorCode

PASSWORD = "s3cret-pw-do-not-leak"
UNREACHABLE_URL = f"postgresql+asyncpg://bugproof:{PASSWORD}@127.0.0.1:1/bugproof"


def test_database_url_has_no_default() -> None:
    assert Settings(_env_file=None).database_url is None


def test_require_database_url_explains_what_to_set() -> None:
    with pytest.raises(AppError) as caught:
        require_database_url(Settings(_env_file=None))
    assert caught.value.code == ErrorCode.DB_UNAVAILABLE
    assert "BUGPROOF_DATABASE_URL" in caught.value.message
    assert caught.value.details == {"reason": REASON_NOT_CONFIGURED}


def test_build_engine_without_url_fails_clearly() -> None:
    with pytest.raises(AppError) as caught:
        build_engine(Settings(_env_file=None))
    assert caught.value.details["reason"] == REASON_NOT_CONFIGURED


def test_get_engine_without_engine_fails_clearly() -> None:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(AppError) as caught:
        get_engine(request)
    assert caught.value.code == ErrorCode.DB_UNAVAILABLE
    assert caught.value.details["reason"] == REASON_NOT_CONFIGURED


def test_database_url_must_use_asyncpg_and_error_hides_password() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, database_url=f"postgresql://bugproof:{PASSWORD}@127.0.0.1/bugproof")
    assert "postgresql+asyncpg://" in str(caught.value)
    assert PASSWORD not in str(caught.value)


def test_database_url_is_hidden_in_repr() -> None:
    settings = Settings(_env_file=None, database_url=UNREACHABLE_URL)
    assert isinstance(settings.database_url, SecretStr)
    assert PASSWORD not in repr(settings)
    assert PASSWORD not in str(settings.model_dump())


def test_pool_timeout_is_classified_as_pool_exhausted() -> None:
    assert classify_db_error(sa_exc.TimeoutError("QueuePool limit"), connecting=True) == REASON_POOL_EXHAUSTED


def test_migration_head_is_latest_revision() -> None:
    assert migration_head() == "0007"


async def test_unreachable_database_fails_fast_with_retry_after(caplog: pytest.LogCaptureFixture) -> None:
    settings = Settings(_env_file=None, db_connect_timeout_s=0.5, db_unavailable_retry_after_s=7)
    engine = build_engine(settings, url=UNREACHABLE_URL)
    started = time.perf_counter()
    try:
        with pytest.raises(AppError) as caught:
            async with transaction(engine, settings) as conn:
                await conn.execute(text("SELECT 1"))
    finally:
        await engine.dispose()
    assert time.perf_counter() - started < 5
    assert caught.value.code == ErrorCode.DB_UNAVAILABLE
    assert caught.value.details == {"reason": REASON_CONNECT_FAILED, "retry_after_s": 7}
    assert isinstance(caught.value.__cause__, Exception)
    assert PASSWORD not in caplog.text


async def test_transaction_commits_on_success(db_engine: AsyncEngine, settings: Settings) -> None:
    async with transaction(db_engine, settings) as conn:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS commit_probe (x int)"))
        await conn.execute(text("INSERT INTO commit_probe VALUES (1)"))
    async with transaction(db_engine, settings) as conn:
        count = (await conn.execute(text("SELECT count(*) FROM commit_probe"))).scalar_one()
        await conn.execute(text("DROP TABLE commit_probe"))
    assert count == 1


async def test_transaction_rolls_back_on_error(db_engine: AsyncEngine, settings: Settings) -> None:
    async with transaction(db_engine, settings) as conn:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS rollback_probe (x int)"))
    with pytest.raises(AppError):
        async with transaction(db_engine, settings) as conn:
            await conn.execute(text("INSERT INTO rollback_probe VALUES (1)"))
            raise AppError(ErrorCode.INTERNAL_ERROR, "boom")
    async with transaction(db_engine, settings) as conn:
        count = (await conn.execute(text("SELECT count(*) FROM rollback_probe"))).scalar_one()
        await conn.execute(text("DROP TABLE rollback_probe"))
    assert count == 0


async def test_caller_os_error_is_not_mislabeled_as_db_failure(db_engine: AsyncEngine, settings: Settings) -> None:
    with pytest.raises(FileNotFoundError):
        async with transaction(db_engine, settings) as conn:
            await conn.execute(text("SELECT 1"))
            raise FileNotFoundError("not a database problem")


async def test_statement_timeout_maps_to_query_timeout(migrated_database_url: str) -> None:
    settings = Settings(_env_file=None, db_statement_timeout_ms=100)
    engine = build_engine(settings, url=migrated_database_url)
    try:
        with pytest.raises(AppError) as caught:
            async with transaction(engine, settings) as conn:
                await conn.execute(text("SELECT pg_sleep(2)"))
    finally:
        await engine.dispose()
    assert caught.value.details["reason"] == REASON_QUERY_TIMEOUT


async def test_exhausted_pool_fails_fast(migrated_database_url: str) -> None:
    settings = Settings(_env_file=None, db_pool_size=1, db_max_overflow=0, db_pool_timeout_s=0.2)
    engine = build_engine(settings, url=migrated_database_url)
    holding = asyncio.Event()
    release = asyncio.Event()

    async def hold_connection() -> None:
        async with transaction(engine, settings) as conn:
            await conn.execute(text("SELECT 1"))
            holding.set()
            await release.wait()

    holder = asyncio.create_task(hold_connection())
    try:
        await holding.wait()
        with pytest.raises(AppError) as caught:
            async with transaction(engine, settings):
                pass
    finally:
        release.set()
        await holder
        await engine.dispose()
    assert caught.value.details["reason"] == REASON_POOL_EXHAUSTED
