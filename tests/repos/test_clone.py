import asyncio
import os
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.repos import controller
from app.repos.controller import (
    acquire_clone_slot,
    build_git_env,
    clone_repo,
    inspect_repo,
    resolve_inside_repo,
    run_git_blocking,
)
from tests.repos.github_fakes import SHA, build_settings, make_inspection

REAL_REPO_URL = "https://github.com/pallets/itsdangerous"
REAL_SHA = "672971d66a2ef9f85151e53283113f33d642dabd"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


def fake_git(
    head_sha: str = SHA, fail_step: str | None = None, delay_s: float = 0.0, in_flight: list[int] | None = None
) -> Callable[[list[str], Path, Settings], Awaitable[str]]:
    async def run_git(args: list[str], cwd: Path, settings: Settings) -> str:
        step = args[0]
        if in_flight is not None and step == "init":
            in_flight[0] += 1
            in_flight[1] = max(in_flight[1], in_flight[0])
        await asyncio.sleep(delay_s)
        if step == fail_step:
            raise AppError(ErrorCode.CLONE_FAILED, f"git {step} failed", {"step": step, "reason": "exit_code"})
        if step == "rev-parse":
            if in_flight is not None:
                in_flight[0] -= 1
            return head_sha
        return ""

    return run_git


async def test_clone_success_creates_workspace(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(controller, "run_git", fake_git())

    snapshot = await clone_repo(make_inspection(), settings, asyncio.Semaphore(1), run_id="run-1")

    assert Path(snapshot.local_path) == settings.workspace_root / "run-1" / "repo"
    assert await asyncio.to_thread(Path(snapshot.local_path).is_dir)


async def test_git_failure_removes_workspace(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(controller, "run_git", fake_git(fail_step="fetch"))

    with pytest.raises(AppError) as caught:
        await clone_repo(make_inspection(), settings, asyncio.Semaphore(1), run_id="run-1")

    assert caught.value.code is ErrorCode.CLONE_FAILED
    assert caught.value.details["step"] == "fetch"
    assert not (settings.workspace_root / "run-1").exists()


async def test_sha_mismatch_fails_and_cleans_up(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(controller, "run_git", fake_git(head_sha="b" * 40))

    with pytest.raises(AppError) as caught:
        await clone_repo(make_inspection(), settings, asyncio.Semaphore(1), run_id="run-1")

    assert caught.value.details["reason"] == "sha_mismatch"
    assert not (settings.workspace_root / "run-1").exists()


async def test_existing_workspace_is_never_deleted(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(controller, "run_git", fake_git())
    existing = settings.workspace_root / "run-1"
    existing.mkdir(parents=True)
    (existing / "keep.txt").write_text("other run")

    with pytest.raises(AppError) as caught:
        await clone_repo(make_inspection(), settings, asyncio.Semaphore(1), run_id="run-1")

    assert caught.value.details == {"step": "workspace", "reason": "exists"}
    assert (existing / "keep.txt").read_text() == "other run"


@pytest.mark.parametrize("run_id", ["../escape", "a/b", "a\\b", "", "x" * 65, "C:"])
async def test_unsafe_run_id_is_rejected(settings: Settings, run_id: str) -> None:
    with pytest.raises(AppError) as caught:
        await clone_repo(make_inspection(), settings, asyncio.Semaphore(1), run_id=run_id)

    assert caught.value.code is ErrorCode.VALIDATION_ERROR


async def test_concurrent_clones_respect_the_limit(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    in_flight = [0, 0]
    monkeypatch.setattr(controller, "run_git", fake_git(delay_s=0.01, in_flight=in_flight))
    slots = asyncio.Semaphore(2)

    snapshots = await asyncio.gather(*(clone_repo(make_inspection(), settings, slots) for _ in range(6)))

    assert in_flight[1] == 2
    assert len({snapshot.local_path for snapshot in snapshots}) == 6


async def test_failed_clone_releases_its_slot(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(controller, "run_git", fake_git(fail_step="fetch"))
    with pytest.raises(AppError):
        await clone_repo(make_inspection(), settings, slots)

    monkeypatch.setattr(controller, "run_git", fake_git())
    await clone_repo(make_inspection(), settings, slots)

    assert not slots.locked()


async def test_full_slots_raise_server_busy_after_bounded_wait(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, clone_queue_timeout_s=0.05, server_busy_retry_after_s=7)
    slots = asyncio.Semaphore(1)
    await slots.acquire()

    started = asyncio.get_running_loop().time()
    with pytest.raises(AppError) as caught:
        async with acquire_clone_slot(slots, settings):
            pass
    waited = asyncio.get_running_loop().time() - started

    assert caught.value.code is ErrorCode.SERVER_BUSY
    assert caught.value.details == {"retry_after_s": 7}
    assert 0.04 <= waited < 1.0
    slots.release()
    assert not slots.locked()


async def test_waiting_clone_gets_slot_when_one_frees_up(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, clone_queue_timeout_s=2.0)
    slots = asyncio.Semaphore(1)
    await slots.acquire()
    asyncio.get_running_loop().call_later(0.02, slots.release)

    async with acquire_clone_slot(slots, settings):
        assert slots.locked()

    assert not slots.locked()


def test_git_timeout_becomes_clone_failed(monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path) -> None:
    def raise_timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(controller.subprocess, "run", raise_timeout)

    with pytest.raises(AppError) as caught:
        run_git_blocking(["fetch"], tmp_path, settings)

    assert caught.value.details == {"step": "fetch", "reason": "timeout"}


def test_missing_git_becomes_clone_failed(monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path) -> None:
    def raise_missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(controller.subprocess, "run", raise_missing)

    with pytest.raises(AppError) as caught:
        run_git_blocking(["init"], tmp_path, settings)

    assert caught.value.details == {"step": "init", "reason": "git_missing"}


def test_git_error_exit_hides_stderr_from_client(settings: Settings, tmp_path: Path) -> None:
    with pytest.raises(AppError) as caught:
        run_git_blocking(["rev-parse", "HEAD"], tmp_path, settings)

    assert caught.value.details["reason"] == "exit_code"
    assert "fatal" not in caught.value.message


def test_git_env_hides_bugproof_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGPROOF_GITHUB_TOKEN", "ghp_secret")

    env = build_git_env()

    assert "BUGPROOF_GITHUB_TOKEN" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("x = 1\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    return root


@pytest.mark.parametrize(
    "path", ["pkg/mod.py", "./pkg/mod.py", "pkg/../pkg/mod.py", "pkg", "new_file.py", ".gitignore"]
)
def test_paths_inside_repo_are_allowed(repo_root: Path, path: str) -> None:
    resolved = resolve_inside_repo(repo_root, path)

    assert resolved.is_relative_to(repo_root.resolve())


@pytest.mark.parametrize(
    "path",
    [
        "../outside.txt",
        "pkg/../../outside.txt",
        "../repo-sibling/x.py",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "C:/Windows/win.ini",
        "C:foo",
        "\\\\server\\share\\x",
        "\\Windows",
        "pkg/mod.py::$DATA",
        "pkg/mod.py\x00.txt",
        "",
        "   ",
        ".git",
        ".git/config",
        ".GIT/config",
        "pkg/../.Git/config",
        ".git./config",
        ".git /config",
        "GIT~1/config",
    ],
)
def test_paths_escaping_repo_are_refused(repo_root: Path, path: str) -> None:
    with pytest.raises(AppError) as caught:
        resolve_inside_repo(repo_root, path)

    assert caught.value.code is ErrorCode.PATH_NOT_ALLOWED
    assert caught.value.details == {"path": path}


def test_symlink_pointing_outside_is_refused(repo_root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    try:
        os.symlink(outside, repo_root / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("this OS user cannot create symlinks")

    with pytest.raises(AppError) as caught:
        resolve_inside_repo(repo_root, "link.txt")

    assert caught.value.code is ErrorCode.PATH_NOT_ALLOWED


@pytest.mark.network
@pytest.mark.timeout(300)
async def test_real_inspect_and_clone_pins_exact_commit(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, http_backoff_base_s=0.5)
    async with controller.build_github_client(settings) as client:
        try:
            inspection = await inspect_repo(client, REAL_REPO_URL, REAL_SHA, settings)
        except AppError as exc:
            if exc.code is ErrorCode.GITHUB_RATE_LIMITED:
                pytest.skip("GitHub rate limit reached; set BUGPROOF_GITHUB_TOKEN or retry later")
            raise

    snapshot = await clone_repo(inspection, settings, asyncio.Semaphore(1))

    repo_root = Path(snapshot.local_path)
    assert inspection.commit_sha == REAL_SHA
    assert (repo_root / ".git").is_dir()
    assert resolve_inside_repo(repo_root, "pyproject.toml").is_file()
    head = run_git_blocking(["rev-parse", "HEAD"], repo_root, settings)
    assert head == REAL_SHA
