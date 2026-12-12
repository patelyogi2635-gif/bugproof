import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.sandbox.controller import exec_in_session, open_sandbox_session
from app.sandbox.model import BaselineStatus, SandboxInfo, SandboxSession, TestOutcome
from tests.sandbox.docker_helpers import containers_of, small_settings

SEEDED = Path(__file__).parents[1] / "agent" / "fixtures" / "seeded"
REPRO = "test_bugproof_repro.py"
FAILING_REPRO = """from seeded.chunks import chunk


def test_last_chunk_is_kept() -> None:
    actual = chunk([1, 2, 3, 4, 5], 2)
    assert actual == [[1, 2], [3, 4], [5]], f"BUGPROOF_ACTUAL={actual!r}"
"""
LITTERING_REPRO = """import os
from pathlib import Path


def test_litter() -> None:
    Path("/dev/shm/bugproof_litter").write_text("x")
    Path("/tmp/bugproof_litter").write_text("x")
    Path("/work/bugproof_litter").write_text("x")
    Path("/work/home/bugproof_litter").write_text("x")
    Path("seeded/chunks.py").write_text("def chunk(items, size): return 'patched'")
    os.makedirs("/work/out/deep", exist_ok=True)
"""
CHECKING_REPRO = """from pathlib import Path

from seeded.chunks import chunk


def test_no_litter_survives() -> None:
    assert not Path("/dev/shm/bugproof_litter").exists()
    assert not Path("/tmp/bugproof_litter").exists()
    assert not Path("/work/bugproof_litter").exists()
    assert not Path("/work/home/bugproof_litter").exists()
    assert not Path("/work/out/deep").exists()
    assert chunk([1, 2], 1) == [[1], [2]]
"""
VENV_TAMPER_REPRO = """import glob
import os
from pathlib import Path


def test_tamper() -> None:
    site = glob.glob("/work/venv/lib/python3*/site-packages")[0]
    target = Path(site) / "bugproof_planted.pth"
    target.write_text("")
    os.utime(target, (946684800, 946684800))
"""


def session_settings(tmp_path: Path) -> Settings:
    return small_settings(tmp_path / "ws")


async def open_seeded(tmp_path: Path, info: SandboxInfo, settings: Settings, run_id=None):
    work_dir = tmp_path / "work"
    await asyncio.to_thread(work_dir.mkdir, parents=True, exist_ok=True)
    return open_sandbox_session(SEEDED, work_dir, run_id or uuid4(), uuid4().hex[:8], info, settings)


async def run(session: SandboxSession, code: str, settings: Settings):
    return await exec_in_session(session, {REPRO: code}, [REPRO], settings.session_exec_timeout_s, settings)


@pytest.mark.timeout(240)
async def test_session_runs_a_repro_on_the_installed_repo(sandbox_info: SandboxInfo, tmp_path: Path) -> None:
    settings = session_settings(tmp_path)
    run_id = uuid4()

    async with await open_seeded(tmp_path, sandbox_info, settings, run_id) as session:
        assert session.live and session.unusable_reason is None
        assert (session.report.status, session.report.total) == (BaselineStatus.PASSED, 2)
        result = await run(session, FAILING_REPRO, settings)

    assert result is not None and not result.tampered and not result.timed_out
    assert result.exit_code == 1
    [case] = result.junit.tests
    assert case.outcome == TestOutcome.FAILED
    assert case.details is not None and "BUGPROOF_ACTUAL=[[1, 2], [3, 4]]" in case.details
    assert await containers_of(run_id, settings) == []


@pytest.mark.timeout(240)
async def test_reset_removes_everything_a_repro_left_behind(sandbox_info: SandboxInfo, tmp_path: Path) -> None:
    settings = session_settings(tmp_path)

    async with await open_seeded(tmp_path, sandbox_info, settings) as session:
        littered = await run(session, LITTERING_REPRO, settings)
        checked = await run(session, CHECKING_REPRO, settings)

    assert littered is not None and littered.exit_code == 0 and not littered.tampered
    assert checked is not None and checked.exit_code == 0, checked.output
    assert [case.outcome for case in checked.junit.tests] == [TestOutcome.PASSED]


@pytest.mark.timeout(400)
async def test_venv_tampering_is_caught_and_the_session_is_rebuilt(sandbox_info: SandboxInfo, tmp_path: Path) -> None:
    settings = session_settings(tmp_path)
    run_id = uuid4()

    async with await open_seeded(tmp_path, sandbox_info, settings, run_id) as session:
        tampered = await run(session, VENV_TAMPER_REPRO, settings)
        assert session.tainted
        after = await run(session, FAILING_REPRO, settings)
        rebuilds = session.rebuilds

    assert tampered is not None and tampered.tampered and tampered.tamper_reason == "changed"
    assert after is not None and not after.tampered and after.exit_code == 1
    assert rebuilds == 1
    assert await containers_of(run_id, settings) == []


@pytest.mark.timeout(240)
async def test_plain_baseline_session_is_not_live(sandbox_info: SandboxInfo, tmp_path: Path) -> None:
    settings = session_settings(tmp_path)
    work_dir = tmp_path / "work"
    await asyncio.to_thread(work_dir.mkdir, parents=True, exist_ok=True)

    async with open_sandbox_session(SEEDED, work_dir, uuid4(), "ab12", sandbox_info, settings, keep=False) as session:
        assert not session.live and session.installed_at is None
        assert await exec_in_session(session, {}, [], 5, settings) is None
