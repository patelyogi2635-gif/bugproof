import os
import stat
import tarfile
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.sandbox import controller
from app.sandbox.controller import TAR_MTIME, build_repo_tar, run_baseline
from app.sandbox.model import BaselineStatus, SandboxInfo


def make_repo(root: Path) -> Path:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_bytes(b"x = 1\n")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (root / "sub" / ".GIT").mkdir(parents=True)
    (root / "sub" / ".GIT" / "HEAD").write_text("ref")
    (root / "sub" / "keep.txt").write_text("keep")
    return root


def members(tar_path: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(tar_path) as tar:
        return {member.name: member for member in tar.getmembers()}


def test_tar_skips_git_metadata_in_any_case(settings: Settings, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    dest = tmp_path / "out.tar"

    count = build_repo_tar(repo, dest, settings)

    assert sorted(members(dest)) == ["pkg/mod.py", "run.sh", "sub/keep.txt"]
    assert count == 3


def test_tar_entries_are_normalized(settings: Settings, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    os.chmod(repo / "run.sh", os.stat(repo / "run.sh").st_mode | stat.S_IXUSR)
    dest = tmp_path / "out.tar"

    build_repo_tar(repo, dest, settings)
    entries = members(dest)

    assert all(entry.uid == 0 and entry.gid == 0 and entry.mtime == TAR_MTIME for entry in entries.values())
    assert entries["pkg/mod.py"].mode == 0o644
    if os.name != "nt":
        assert entries["run.sh"].mode == 0o755


def test_tar_content_round_trips(settings: Settings, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    dest = tmp_path / "out.tar"

    build_repo_tar(repo, dest, settings)

    with tarfile.open(dest) as tar:
        assert tar.extractfile("pkg/mod.py").read() == b"x = 1\n"


def test_extracted_files_can_be_zipped(settings: Settings, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    dest = tmp_path / "out.tar"
    unpacked = tmp_path / "unpacked"
    build_repo_tar(repo, dest, settings)

    with tarfile.open(dest) as tar:
        tar.extractall(unpacked, filter="data")

    for path in sorted(unpacked.rglob("*")):
        if path.is_file():
            assert zipfile.ZipInfo.from_file(path, path.name).date_time >= (1980, 1, 1, 0, 0, 0)


def test_symlinks_are_not_packed(settings: Settings, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    try:
        (repo / "escape").symlink_to(tmp_path / "outside.txt")
        (repo / "linkdir").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks needs extra rights on this system")
    (tmp_path / "outside.txt").write_text("secret")
    dest = tmp_path / "out.tar"

    build_repo_tar(repo, dest, settings)

    assert "escape" not in members(dest)
    assert not [name for name in members(dest) if name.startswith("linkdir")]


def test_too_many_files_is_refused(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, max_files=2)
    repo = make_repo(tmp_path / "repo")

    with pytest.raises(AppError) as caught:
        build_repo_tar(repo, tmp_path / "out.tar", settings)
    assert (caught.value.code, caught.value.details) == (ErrorCode.REPO_LIMIT_EXCEEDED, {"reason": "too_many_files"})


def test_too_large_repo_is_refused(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, sandbox_max_repo_mb=1)
    repo = make_repo(tmp_path / "repo")
    (repo / "big.bin").write_bytes(b"0" * (2 * 1024 * 1024))

    with pytest.raises(AppError) as caught:
        build_repo_tar(repo, tmp_path / "out.tar", settings)
    assert (caught.value.code, caught.value.details) == (ErrorCode.REPO_LIMIT_EXCEEDED, {"reason": "repo_too_large"})


async def test_oversized_repo_is_a_repo_outcome_and_never_starts_a_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, sandbox_max_repo_mb=1)
    repo = make_repo(tmp_path / "repo")
    (repo / "big.bin").write_bytes(b"0" * (2 * 1024 * 1024))
    info = SandboxInfo(image_id="sha256:" + "a" * 64, pythons=("3.12", "3.13"))

    async def no_docker(*args: object, **kwargs: object) -> None:
        raise AssertionError("docker must not be called")

    monkeypatch.setattr(controller, "docker", no_docker)
    monkeypatch.setattr(controller, "docker_control", no_docker)

    report = await run_baseline(repo, tmp_path, uuid4(), "abc123", info, settings)

    assert (report.status, report.reason) == (BaselineStatus.REPO_TOO_LARGE, "repo_too_large")
    assert report.total == 0
