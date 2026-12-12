import tarfile
import time
from pathlib import Path
from uuid import UUID

import pytest

from app.core.config import Settings
from app.sandbox.controller import (
    KILL_LEFTOVERS,
    RESET_SCRIPT,
    build_create_args,
    build_exec_args,
    build_files_tar,
    build_pytest_argv,
    build_session_pytest_argv,
    container_labels,
    container_name,
    install_env,
    safe_session_path,
)

RUN_ID = UUID("12345678-1234-5678-1234-567812345678")
NAME = f"bugproof-sbx-{RUN_ID}-abcd1234"
IMAGE = "sha256:" + "a" * 64
FORBIDDEN_FLAGS = (
    "--pid",
    "--privileged",
    "-v",
    "--volume",
    "--mount",
    "--device",
    "--cap-add",
    "--env",
    "-e",
    "--env-file",
)
FORBIDDEN_TEXT = ("seccomp=unconfined", "apparmor=unconfined", "docker.sock", "--userns", "--pid=", "--net=host")


@pytest.fixture
def labels() -> dict[str, str]:
    return container_labels(RUN_ID, "abcd1234", 1_700_000_000)


def test_create_args_golden(settings: Settings, labels: dict[str, str]) -> None:
    args = build_create_args(NAME, labels, IMAGE, needs_network=False, settings=settings)

    assert args == [
        "create",
        "--pull",
        "never",
        "--name",
        NAME,
        "--label",
        "bugproof.attempt=abcd1234",
        "--label",
        "bugproof.created=1700000000",
        "--label",
        f"bugproof.run_id={RUN_ID}",
        "--label",
        "bugproof.sandbox=1",
        "--init",
        "--user",
        "10002:10002",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "2048m",
        "--memory-swap",
        "2048m",
        "--cpus",
        "1",
        "--pids-limit",
        "256",
        "--ulimit",
        "nofile=1024:1024",
        "--ulimit",
        "core=0",
        "--tmpfs",
        "/tmp:rw,exec,nosuid,nodev,size=256m",
        "--tmpfs",
        "/work:rw,exec,nosuid,nodev,size=1024m,uid=10001,gid=10001,mode=0700",
        "--shm-size",
        "64m",
        "--ipc",
        "private",
        "--cgroupns",
        "private",
        "--hostname",
        "sandbox",
        "--log-driver",
        "none",
        "--network",
        "none",
        IMAGE,
        "sleep",
        "infinity",
    ]


@pytest.mark.parametrize("needs_network", [False, True])
def test_create_args_never_weaken_isolation(settings: Settings, labels: dict[str, str], needs_network: bool) -> None:
    args = build_create_args(NAME, labels, IMAGE, needs_network, settings)
    options = args[: args.index(IMAGE)]

    assert not [flag for flag in options if flag in FORBIDDEN_FLAGS]
    assert not [part for part in options if any(text in part for text in FORBIDDEN_TEXT)]
    assert "--network" in options
    assert options[options.index("--network") + 1] in ("none", settings.sandbox_install_network)
    assert options[options.index("--memory") + 1] == options[options.index("--memory-swap") + 1]


def test_install_network_is_only_attached_when_needed(settings: Settings, labels: dict[str, str]) -> None:
    with_net = build_create_args(NAME, labels, IMAGE, True, settings)

    assert with_net[with_net.index("--network") + 1] == "bugproof-sandbox-install"


def test_runtime_is_added_when_configured(tmp_path: Path, labels: dict[str, str]) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, sandbox_runtime="runsc")

    args = build_create_args(NAME, labels, IMAGE, False, settings)

    assert args[args.index("--runtime") + 1] == "runsc"


def test_exec_runs_as_the_sandbox_user_not_the_keeper(settings: Settings) -> None:
    args = build_exec_args(NAME, KILL_LEFTOVERS, settings)

    assert args == ["exec", "--user", "10001:10001", NAME, "sh", "-c", "kill -9 -1"]
    assert settings.sandbox_uid != settings.sandbox_keeper_uid


def test_exec_passes_only_our_variables(settings: Settings) -> None:
    args = build_exec_args(NAME, ["true"], settings, workdir="/work/repo", env={"B": "2", "A": "1"}, interactive=True)

    assert args == [
        "exec",
        "--user",
        "10001:10001",
        "--interactive",
        "--workdir",
        "/work/repo",
        "--env",
        "A=1",
        "--env",
        "B=2",
        NAME,
        "true",
    ]


def test_install_env_points_at_the_proxy(settings: Settings) -> None:
    env = install_env(settings)

    assert env["HTTPS_PROXY"] == "http://egress-proxy:3128"
    assert env["SETUPTOOLS_SCM_PRETEND_VERSION"] == "0.0.0"
    assert not [key for key in env if key.startswith("BUGPROOF_")]


def test_pytest_argv(settings: Settings) -> None:
    argv = build_pytest_argv(settings)

    assert argv[:3] == ["/work/venv/bin/python", "-m", "pytest"]
    assert "no:cacheprovider" in argv
    assert "--junitxml=/work/out/junit.xml" in argv
    assert "--timeout=60" in argv


def test_container_name_and_labels() -> None:
    assert container_name(RUN_ID, "abcd1234") == NAME
    assert container_labels(RUN_ID, "ab", 5)["bugproof.created"] == "5"


@pytest.mark.parametrize("attempt", ["", "ABCD", "ab cd", "a" * 33, "../x"])
def test_bad_attempt_token_is_refused(attempt: str) -> None:
    with pytest.raises(ValueError):
        container_name(RUN_ID, attempt)


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("test_bugproof_repro.py", True),
        ("pkg/module.py", True),
        ("../escape.py", False),
        ("/abs.py", False),
        (".hidden/x.py", False),
        ("pkg/.git/config", False),
        ("pkg//x.py", False),
        ("pkg/x.py\n", False),
    ],
)
def test_safe_session_path(path: str, allowed: bool) -> None:
    assert safe_session_path(path) is allowed


def test_session_pytest_argv_kills_inside_the_container(settings: Settings) -> None:
    argv = build_session_pytest_argv(settings, 60, ["test_bugproof_repro.py"])

    assert argv[:4] == ["timeout", "-s", "KILL", "90"]
    assert "--junitxml=/work/out/session.xml" in argv and "--timeout=60" in argv
    assert argv[-1] == "test_bugproof_repro.py"


def test_suite_runs_keep_the_per_test_limit(settings: Settings) -> None:
    argv = build_session_pytest_argv(settings, 240, [], per_test_timeout_s=60)

    assert argv[:4] == ["timeout", "-s", "KILL", "270"]
    assert "--timeout=60" in argv and argv[-1] == "-rN"


def test_files_tar_uses_the_current_time_so_no_stale_bytecode_matches(tmp_path: Path) -> None:
    before = int(time.time())
    build_files_tar({"pkg/mod.py": "x = 1\n"}, tmp_path / "f.tar")

    with tarfile.open(tmp_path / "f.tar") as archive:
        [member] = archive.getmembers()
    assert member.name == "pkg/mod.py" and member.mtime >= before


def test_files_tar_refuses_unsafe_paths(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        build_files_tar({"../x.py": "x"}, tmp_path / "f.tar")


def test_reset_script_keeps_only_the_venv_and_snapshot() -> None:
    assert '"/work/venv|/work/.snapshot"' not in RESET_SCRIPT
    assert 'case "$path" in /work/venv|/work/.snapshot) continue;; esac' in RESET_SCRIPT
    assert "/dev/shm/*" in RESET_SCRIPT and '[ "$entries" = ".snapshot home out repo venv " ]' in RESET_SCRIPT
