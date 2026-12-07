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

from app.core.db import build_alembic_config, load_all_tables, migration_head
from app.runs.model import FindingStatus, RunStatus
from app.sandbox.model import BaselineStatus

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
    return compare_metadata(context, load_all_tables())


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


INSERT_WITH_LEASE = text(
    "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha, status, lease_token, lease_owner, "
    "lease_expires_at) VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :sha, :status, "
    "CASE WHEN :leased THEN gen_random_uuid() END, CASE WHEN :leased THEN 'w' END, "
    "CASE WHEN :leased THEN now() END)"
)


@pytest.mark.parametrize("status", list(RunStatus))
async def test_run_status_check_accepts_every_enum_value(db_engine: AsyncEngine, status: RunStatus) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            INSERT_WITH_LEASE, {"sha": SHA, "status": status.value, "leased": status == RunStatus.RUNNING}
        )


@pytest.mark.parametrize(
    ("status", "leased"),
    [(RunStatus.RUNNING, False), (RunStatus.QUEUED, True), (RunStatus.DONE, True), (RunStatus.FAILED, True)],
)
async def test_lease_exists_exactly_when_running(db_engine: AsyncEngine, status: RunStatus, leased: bool) -> None:
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(INSERT_WITH_LEASE, {"sha": SHA, "status": status.value, "leased": leased})


async def test_repo_maps_checks_reject_bad_values(db_engine: AsyncEngine) -> None:
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO repo_maps (commit_sha, schema_version, config_hash, map_json, size_bytes) "
                    "VALUES ('XYZ', 1, 'h', '{}', 2)"
                )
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
                "INSERT INTO findings (id, run_id, seq, source, status, severity, file_path, title) "
                "VALUES (gen_random_uuid(), :run_id, 1, 'scanner', :status, 'high', 'a.py', 't')"
            ),
            {"run_id": run_id, "status": status.value},
        )


@pytest.mark.parametrize(
    ("column", "value"),
    [("status", "paused"), ("commit_sha", "XYZ"), ("commit_sha", "A" * 40), ("event_seq", -1), ("attempts", -1)],
)
async def test_run_checks_reject_bad_values(db_engine: AsyncEngine, column: str, value: object) -> None:
    values = {"status": "queued", "commit_sha": SHA, "event_seq": 0, "attempts": 0, column: value}
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha, status, event_seq, attempts) "
                    "VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :commit_sha, :status, "
                    ":event_seq, :attempts)"
                ),
                values,
            )


INSERT_RUN = text(
    "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha) "
    "VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :sha) RETURNING id"
)
INSERT_BASELINE = text(
    "INSERT INTO run_baselines (run_id, commit_sha, status, image_id, total, passed, failed, errors, skipped, report) "
    "VALUES (:run_id, :sha, :status, 'sha256:x', :total, 0, 0, 0, 0, '{}'::jsonb)"
)


@pytest.mark.parametrize("status", list(BaselineStatus))
async def test_baseline_status_check_accepts_every_enum_value(db_engine: AsyncEngine, status: BaselineStatus) -> None:
    async with db_engine.begin() as conn:
        run_id = (await conn.execute(INSERT_RUN, {"sha": SHA})).scalar_one()
        await conn.execute(INSERT_BASELINE, {"run_id": run_id, "sha": SHA, "status": status.value, "total": 0})


@pytest.mark.parametrize(
    ("column", "value"), [("status", "maybe"), ("sha", "XYZ"), ("total", -1)], ids=["status", "sha", "count"]
)
async def test_baseline_checks_reject_bad_values(db_engine: AsyncEngine, column: str, value: object) -> None:
    async with db_engine.begin() as conn:
        run_id = (await conn.execute(INSERT_RUN, {"sha": SHA})).scalar_one()
    values = {"run_id": run_id, "sha": SHA, "status": "passed", "total": 0, column: value}
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(INSERT_BASELINE, values)


async def test_deleting_a_run_deletes_its_baseline(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        run_id = (await conn.execute(INSERT_RUN, {"sha": SHA})).scalar_one()
        await conn.execute(INSERT_BASELINE, {"run_id": run_id, "sha": SHA, "status": "passed", "total": 0})
        await conn.execute(text("DELETE FROM runs WHERE id = :run_id"), {"run_id": run_id})
        remaining = (await conn.execute(text("SELECT count(*) FROM run_baselines"))).scalar_one()
    assert remaining == 0


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ("1, 'critical', NULL", "ck_findings_severity_valid"),
        ("0, 'high', NULL", "ck_findings_seq_positive"),
        (
            "1, 'high', NULL), (gen_random_uuid(), :run_id, 1, 'scanner', 'low', 'b.py', 't', NULL",
            "uq_findings_run_id_seq",
        ),
        (
            "1, 'high', 'fp'), (gen_random_uuid(), :run_id, 2, 'scanner', 'low', 'b.py', 't', 'fp'",
            "uq_findings_run_id_fingerprint",
        ),
    ],
)
async def test_finding_checks_reject_bad_values(db_engine: AsyncEngine, values: str, constraint: str) -> None:
    seq, severity, fingerprint = values.split(", ", 2)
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
    with pytest.raises(IntegrityError) as caught:
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO findings (id, run_id, seq, source, severity, file_path, title, fingerprint) "
                    f"VALUES (gen_random_uuid(), :run_id, {seq}, 'scanner', {severity}, 'a.py', 't', {fingerprint})"
                ),
                {"run_id": run_id},
            )
    assert constraint in str(caught.value)
