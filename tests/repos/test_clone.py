import asyncio
import os
import stat
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from app.core import process
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.repos import controller
from app.repos.controller import (
    build_git_env,
    checkout_commit,
    inspect_repo,
    is_within,
    remove_tree_blocking,
    remove_workspace,
    resolve_inside_repo,
    retry_writable_handler,
    run_git,
)
from tests.repos.github_fakes import SHA, build_settings

REAL_REPO_URL = "https://github.com/pallets/itsdangerous"
REAL_SHA = "672971d66a2ef9f85151e53283113f33d642dabd"
CLONE_URL = "https://github.com/a/b.git"
LATE_FILE = "late.txt"
SLOW_ALIAS = ["-c", f"alias.slow=!sleep 3; echo late > {LATE_FILE}", "slow"]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


def fake_git(
    head_sha: str = SHA, fail_step: str | None = None
) -> Callable[[list[str], Path, Settings], Awaitable[str]]:
    async def run_git(args: list[str], cwd: Path, settings: Settings) -> str:
        step = args[0]
        if step == fail_step:
            raise AppError(ErrorCode.CLONE_FAILED, f"git {step} failed", {"step": step, "reason": "exit_code"})
        return head_sha if step == "rev-parse" else ""

    return run_git


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "gitrepo"
    root.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True, capture_output=True)
    return root


async def no_late_write(folder: Path, wait_s: float = 4.0) -> bool:
    await asyncio.sleep(wait_s)
    return not (folder / LATE_FILE).exists()


async def test_checkout_runs_the_pinned_steps(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    steps: list[str] = []
    inner = fake_git()

    async def recording(args: list[str], cwd: Path, settings: Settings) -> str:
        steps.append(args[0])
        return await inner(args, cwd, settings)

    monkeypatch.setattr(controller, "run_git", recording)
    await checkout_commit(CLONE_URL, SHA, tmp_path, settings)
    assert steps == ["init", "remote", "fetch", "checkout", "rev-parse"]


async def test_sha_mismatch_fails(monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path) -> None:
    monkeypatch.setattr(controller, "run_git", fake_git(head_sha="b" * 40))
    with pytest.raises(AppError) as caught:
        await checkout_commit(CLONE_URL, SHA, tmp_path, settings)
    assert caught.value.details == {"step": "rev-parse", "reason": "sha_mismatch"}


async def test_git_failure_propagates(monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path) -> None:
    monkeypatch.setattr(controller, "run_git", fake_git(fail_step="fetch"))
    with pytest.raises(AppError) as caught:
        await checkout_commit(CLONE_URL, SHA, tmp_path, settings)
    assert caught.value.details["step"] == "fetch"


async def test_missing_git_becomes_clone_failed(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    def raise_missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(process.subprocess, "Popen", raise_missing)
    with pytest.raises(AppError) as caught:
        await run_git(["init"], tmp_path, settings)
    assert caught.value.details == {"step": "init", "reason": "git_missing"}


async def test_git_error_exit_hides_stderr_from_client(settings: Settings, tmp_path: Path) -> None:
    with pytest.raises(AppError) as caught:
        await run_git(["rev-parse", "HEAD"], tmp_path, settings)
    assert caught.value.details["reason"] == "exit_code"
    assert "fatal" not in caught.value.message


async def test_git_output_is_returned(settings: Settings, git_repo: Path) -> None:
    assert await run_git(["rev-parse", "--is-inside-work-tree"], git_repo, settings) == "true"


async def test_cancelled_git_kills_its_whole_process_tree(settings: Settings, git_repo: Path) -> None:
    task = asyncio.create_task(run_git(SLOW_ALIAS, git_repo, settings))
    await asyncio.sleep(0.8)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 1.5
    assert await no_late_write(git_repo)


async def test_git_timeout_kills_its_whole_process_tree(tmp_path: Path, git_repo: Path) -> None:
    quick = build_settings(tmp_path, clone_timeout_s=0.8)
    started = time.monotonic()
    with pytest.raises(AppError) as caught:
        await run_git(SLOW_ALIAS, git_repo, quick)
    assert caught.value.details == {"step": "-c", "reason": "timeout"}
    assert time.monotonic() - started < 2.5
    assert await no_late_write(git_repo)


async def test_job_timeout_around_git_kills_the_tree(settings: Settings, git_repo: Path) -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.8):
            await run_git(SLOW_ALIAS, git_repo, settings)
    assert time.monotonic() - started < 2.0
    assert await no_late_write(git_repo)


@pytest.fixture
def chmod_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real_chmod = os.chmod

    def recording(path: str, mode: int, *args: object, **kwargs: object) -> None:
        calls.append(os.path.abspath(path))
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", recording)
    return calls


@pytest.fixture
def nested_root(tmp_path: Path) -> Path:
    root = tmp_path / "parent" / "ws"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "file.txt").write_text("x")
    return root


@pytest.mark.parametrize(
    ("relative", "expected"),
    [("ws", True), ("ws/sub/file.txt", True), ("ws/./sub", True), (".", False), ("ws2", False), ("ws/../x", False)],
)
def test_is_within(tmp_path: Path, relative: str, expected: bool) -> None:
    assert is_within(str(tmp_path / relative), str(tmp_path / "ws")) is expected


def test_remove_tree_clears_read_only_files(tmp_path: Path, chmod_calls: list[str]) -> None:
    root = tmp_path / "ws"
    (root / ".git" / "objects" / "pack").mkdir(parents=True)
    pack = root / ".git" / "objects" / "pack" / "pack-1.pack"
    pack.write_bytes(b"x")
    os.chmod(pack, stat.S_IREAD)
    os.chmod(root / ".git" / "objects" / "pack", stat.S_IREAD | stat.S_IEXEC)
    chmod_calls.clear()

    assert remove_tree_blocking(root) == []
    assert not root.exists()
    assert all(is_within(path, str(root)) for path in chmod_calls)


def test_failed_root_delete_never_touches_the_root_parent(nested_root: Path, chmod_calls: list[str]) -> None:
    left: list[str] = []
    handler = retry_writable_handler(str(nested_root), left)

    handler(os.rmdir, str(nested_root), PermissionError("refused"))

    assert left == [str(nested_root)]
    assert os.path.abspath(nested_root.parent) not in chmod_calls
    assert chmod_calls == [os.path.abspath(nested_root)]


def test_failed_child_delete_changes_only_entries_inside_the_root(nested_root: Path, chmod_calls: list[str]) -> None:
    left: list[str] = []
    target = nested_root / "sub" / "file.txt"

    retry_writable_handler(str(nested_root), left)(os.unlink, str(target), PermissionError("refused"))

    assert left == [] and not target.exists()
    assert chmod_calls == [os.path.abspath(target.parent), os.path.abspath(target)]


def test_path_outside_the_root_is_never_changed(nested_root: Path, tmp_path: Path, chmod_calls: list[str]) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    left: list[str] = []

    retry_writable_handler(str(nested_root), left)(os.unlink, str(outside), PermissionError("refused"))

    assert left == [str(outside)]
    assert chmod_calls == []
    assert outside.read_text() == "keep me"


def test_symlink_inside_the_root_is_not_followed(nested_root: Path, tmp_path: Path, chmod_calls: list[str]) -> None:
    target = tmp_path / "secret.txt"
    target.write_text("secret")
    link = nested_root / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("this OS user cannot create symlinks")
    left: list[str] = []

    retry_writable_handler(str(nested_root), left)(os.unlink, str(link), PermissionError("refused"))

    assert os.path.abspath(target) not in chmod_calls
    assert os.path.abspath(link) not in chmod_calls
    assert target.read_text() == "secret"


def test_non_delete_failures_are_recorded_not_retried(nested_root: Path, chmod_calls: list[str]) -> None:
    left: list[str] = []
    handler = retry_writable_handler(str(nested_root), left)

    handler(os.open, str(nested_root / "sub"), PermissionError("refused"))
    handler(os.scandir, str(nested_root / "sub"), PermissionError("refused"))

    assert left == [str(nested_root / "sub")] * 2
    assert chmod_calls == []


def test_remove_tree_of_missing_folder_is_fine(tmp_path: Path) -> None:
    assert remove_tree_blocking(tmp_path / "missing") == []


async def test_remove_workspace_reports_success(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "a").mkdir(parents=True)
    assert await remove_workspace(root) is True
    assert not root.exists()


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
async def test_real_inspect_and_checkout_pins_exact_commit(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, http_backoff_base_s=0.5)
    async with controller.build_github_client(settings) as client:
        try:
            inspection = await inspect_repo(client, REAL_REPO_URL, REAL_SHA, settings)
        except AppError as exc:
            if exc.code is ErrorCode.GITHUB_RATE_LIMITED:
                pytest.skip("GitHub rate limit reached; set BUGPROOF_GITHUB_TOKEN or retry later")
            raise

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    await checkout_commit(inspection.metadata.clone_url, inspection.commit_sha, repo_root, settings)

    assert inspection.commit_sha == REAL_SHA
    assert (repo_root / ".git").is_dir()
    assert resolve_inside_repo(repo_root, "pyproject.toml").is_file()
    assert await run_git(["rev-parse", "HEAD"], repo_root, settings) == REAL_SHA
