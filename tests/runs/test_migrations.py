import asyncio

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.db import build_alembic_config, migration_head
from app.runs.model import FindingStatus, RunStatus
from app.runs.repository import metadata

SHA = "a" * 40


async def read_current_revision(url: str) -> str | None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            exists = (await conn.execute(text("SELECT to_regclass('alembic_version')"))).scalar_one()
            if exists is None:
                return None
            return (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()
    finally:
        await engine.dispose()


def diff_models_against_database(connection: Connection) -> list[object]:
    context = MigrationContext.configure(connection, opts={"compare_type": True})
    return compare_metadata(context, metadata)


async def read_drift(url: str) -> list[object]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(diff_models_against_database)
    finally:
        await engine.dispose()


def test_upgrade_downgrade_upgrade_round_trip(migrated_database_url: str) -> None:
    config = build_alembic_config(migrated_database_url)
    try:
        command.downgrade(config, "base")
        assert asyncio.run(read_current_revision(migrated_database_url)) is None
    finally:
        command.upgrade(config, "head")
    assert asyncio.run(read_current_revision(migrated_database_url)) == migration_head()


def test_models_match_migrated_schema(migrated_database_url: str) -> None:
    assert asyncio.run(read_drift(migrated_database_url)) == []


@pytest.mark.parametrize("status", list(RunStatus))
async def test_run_status_check_accepts_every_enum_value(db_engine: AsyncEngine, status: RunStatus) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha, status) "
                "VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :sha, :status)"
            ),
            {"sha": SHA, "status": status.value},
        )


@pytest.mark.parametrize("status", list(FindingStatus))
async def test_finding_status_check_accepts_every_enum_value(db_engine: AsyncEngine, status: FindingStatus) -> None:
    async with db_engine.begin() as conn:
        run_id = (
            await conn.execute(
                text(
                    "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha) "
                    "VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :sha) RETURNING id"
                ),
                {"sha": SHA},
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO findings (id, run_id, source, status, file_path, title) "
                "VALUES (gen_random_uuid(), :run_id, 'ruff', :status, 'a.py', 't')"
            ),
            {"run_id": run_id, "status": status.value},
        )


@pytest.mark.parametrize(
    ("column", "value"),
    [("status", "paused"), ("commit_sha", "XYZ"), ("commit_sha", "A" * 40), ("event_seq", -1)],
)
async def test_run_checks_reject_bad_values(db_engine: AsyncEngine, column: str, value: object) -> None:
    values = {"status": "queued", "commit_sha": SHA, "event_seq": 0, column: value}
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha, status, event_seq) "
                    "VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :commit_sha, :status, "
                    ":event_seq)"
                ),
                values,
            )
