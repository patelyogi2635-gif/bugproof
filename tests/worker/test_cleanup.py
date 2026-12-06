import os
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.runs.model import RunRecord, RunStatus
from app.runs.repository import claim_next_run, insert_run, transition_status
from app.worker.controller import attempt_name, cleanup_workspaces, plan_cleanup, scan_workspaces
from app.worker.model import AttemptFolder, RunFolder

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
TTL_S = 3600
OLD = NOW - timedelta(seconds=TTL_S + 60)
FRESH = NOW - timedelta(seconds=60)


def build(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, workspace_root=tmp_path / "ws", workspace_ttl_s=TTL_S)


def record(status: RunStatus, finished_at: datetime | None = None, attempts: int = 1) -> RunRecord:
    running = status == RunStatus.RUNNING
    return RunRecord(
        id=uuid4(),
        repo_full_name="a/b",
        repo_url="https://github.com/a/b",
        ref="main",
        commit_sha="e" * 40,
        status=status,
        event_seq=1,
        attempts=attempts,
        lease_token=uuid4() if running else None,
        lease_owner="w" if running else None,
        lease_expires_at=NOW if running else None,
        created_at=OLD,
        updated_at=finished_at or OLD,
        finished_at=finished_at,
    )


def folder(run_id: UUID, *attempts: tuple[str, datetime], modified: datetime = OLD) -> RunFolder:
    root = Path("ws") / str(run_id)
    return RunFolder(
        run_id=run_id,
        path=root,
        modified_at=modified,
        attempts=[AttemptFolder(name=name, path=root / name, modified_at=when) for name, when in attempts],
    )


def test_orphan_folder_goes_only_after_the_ttl(tmp_path: Path) -> None:
    old, fresh = uuid4(), uuid4()
    plan = plan_cleanup([folder(old), folder(fresh, modified=FRESH)], {}, NOW, build(tmp_path))
    assert plan == [Path("ws") / str(old)]


def test_finished_runs_go_a_ttl_after_they_finished(tmp_path: Path) -> None:
    done_old = record(RunStatus.DONE, finished_at=OLD)
    failed_old = record(RunStatus.FAILED, finished_at=OLD)
    done_fresh = record(RunStatus.DONE, finished_at=FRESH)
    runs = {run.id: run for run in (done_old, failed_old, done_fresh)}
    folders = [folder(run.id, ("attempt-1-aaaaaaaa", OLD)) for run in runs.values()]

    plan = plan_cleanup(folders, runs, NOW, build(tmp_path))

    assert plan == [Path("ws") / str(done_old.id), Path("ws") / str(failed_old.id)]


def test_running_run_keeps_its_current_attempt_even_when_old(tmp_path: Path) -> None:
    run = record(RunStatus.RUNNING, attempts=3)
    current = attempt_name(run)
    target = folder(
        run.id,
        ("attempt-1-11111111", OLD),
        ("attempt-2-22222222", FRESH),
        (current, OLD),
    )

    plan = plan_cleanup([target], {run.id: run}, NOW, build(tmp_path))

    assert plan == [Path("ws") / str(run.id) / "attempt-1-11111111"]


def test_queued_run_drops_only_old_attempts(tmp_path: Path) -> None:
    run = record(RunStatus.QUEUED, attempts=2)
    target = folder(run.id, ("attempt-1-11111111", OLD), ("attempt-2-22222222", FRESH))

    plan = plan_cleanup([target], {run.id: run}, NOW, build(tmp_path))

    assert plan == [Path("ws") / str(run.id) / "attempt-1-11111111"]


def test_scan_lists_only_run_folders_and_their_attempts(tmp_path: Path) -> None:
    settings = build(tmp_path)
    run_id = uuid4()
    (settings.workspace_root / str(run_id) / "attempt-1-abcdef12" / "repo").mkdir(parents=True)
    (settings.workspace_root / str(run_id) / "notes").mkdir()
    (settings.workspace_root / "not-a-run").mkdir()
    (settings.workspace_root / uuid4().hex).write_text("a file, not a folder")

    [scanned] = scan_workspaces(settings.workspace_root)

    assert scanned.run_id == run_id
    assert [attempt.name for attempt in scanned.attempts] == ["attempt-1-abcdef12"]
    assert scan_workspaces(tmp_path / "missing") == []


def age(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


async def make_run(engine: AsyncEngine, settings: Settings, number: int) -> RunRecord:
    async with transaction(engine, settings) as conn:
        return await insert_run(conn, uuid4(), "a/b", "https://github.com/a/b", "main", f"{number:040x}")


async def test_cleanup_deletes_what_the_plan_says(db_engine: AsyncEngine, tmp_path: Path) -> None:
    settings = build(tmp_path)
    root = settings.workspace_root
    finished = await make_run(db_engine, settings, 1)
    running = await make_run(db_engine, settings, 2)
    async with transaction(db_engine, settings) as conn:
        claimed = await claim_next_run(conn, "w", 60)
        assert claimed.id == finished.id
        await transition_status(conn, finished.id, RunStatus.FAILED, frozenset({RunStatus.RUNNING}), "x", "x")
        claimed = await claim_next_run(conn, "w", 60)
        assert claimed.id == running.id
    async with db_engine.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE runs SET finished_at = now() - interval '2 hours' WHERE id = $1", (finished.id,)
        )

    pack = root / str(finished.id) / "attempt-1-aaaaaaaa" / "repo" / ".git" / "objects" / "pack" / "p.pack"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(b"x")
    os.chmod(pack, stat.S_IREAD)
    current = root / str(running.id) / attempt_name(claimed)
    stale = root / str(running.id) / "attempt-0-bbbbbbbb"
    current.mkdir(parents=True)
    stale.mkdir()
    orphan = root / str(uuid4())
    orphan.mkdir()
    for path in (current, stale, orphan):
        age(path, TTL_S * 2)

    removed = await cleanup_workspaces(db_engine, settings)

    assert removed == 3
    assert not (root / str(finished.id)).exists()
    assert not stale.exists() and not orphan.exists()
    assert current.is_dir()
