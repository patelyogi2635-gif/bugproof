import asyncio
import io
import json
import logging
import math
import os
import re
import stat
import subprocess
import tarfile
import time
import tomllib
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID
from xml.etree.ElementTree import Element, ParseError

from defusedxml.ElementTree import fromstring
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.process import ProcessResult, TimeoutHook, capped_text, clean_env, run_process
from app.sandbox.model import (
    BaselineStatus,
    ContainerInfo,
    InstallPlan,
    JunitReport,
    ReportState,
    SandboxInfo,
    SandboxReport,
    SandboxSession,
    SessionExec,
    TestCaseResult,
    TestOutcome,
)

logger = logging.getLogger(__name__)

LABEL_SANDBOX = "bugproof.sandbox"
LABEL_RUN_ID = "bugproof.run_id"
LABEL_ATTEMPT = "bugproof.attempt"
LABEL_CREATED = "bugproof.created"
LABEL_PYTHONS = "bugproof.pythons"
LABEL_IMAGE_VERSION = "bugproof.image_version"
CONTAINER_PREFIX = "bugproof-sbx-"
ATTEMPT_PATTERN = re.compile(r"[0-9a-f]{1,32}")
KIND_PATTERN = re.compile(r"[a-z]{1,10}")
REPO_DIR = "/work/repo"
OUT_DIR = "/work/out"
HOME_DIR = "/work/home"
VENV_DIR = "/work/venv"
VENV_PYTHON = "/work/venv/bin/python"
JUNIT_PATH = "/work/out/junit.xml"
SESSION_JUNIT_PATH = "/work/out/session.xml"
SNAPSHOT_DIR = "/work/.snapshot"
SNAPSHOT_TAR = "/work/.snapshot/repo.tar"
UV_CACHE_DIR = "/work/.uv-cache"
WORK_ENTRIES = (".snapshot", "home", "out", "repo", "venv")
RESET_OK = "BUGPROOF_RESET_OK"
INSTALLED_AT_PATTERN = re.compile(r"[0-9]{1,12}(\.[0-9]{1,9})?")
SNAPSHOT_SCRIPT = (
    f"set -e; mkdir -p {SNAPSHOT_DIR}; tar -c -f {SNAPSHOT_TAR} -C {REPO_DIR} .; rm -rf {UV_CACHE_DIR}; date +%s.%N"
)
RESET_SCRIPT = (
    "for path in /work/* /work/.[!.]* /work/..?* /tmp/* /tmp/.[!.]* /tmp/..?* "
    "/dev/shm/* /dev/shm/.[!.]* /dev/shm/..?*; do "
    '[ -e "$path" ] || [ -L "$path" ] || continue; '
    f'case "$path" in {VENV_DIR}|{SNAPSHOT_DIR}) continue;; esac; '
    '[ -L "$path" ] || chmod -R u+rwX "$path" 2>/dev/null; '
    'rm -rf -- "$path" || exit 3; done; '
    f"mkdir {REPO_DIR} {OUT_DIR} {HOME_DIR} || exit 4; "
    f"tar -x -f {SNAPSHOT_TAR} -C {REPO_DIR} --no-same-owner || exit 4; "
    'entries=$(ls -A /work | LC_ALL=C sort | tr "\\n" " "); '
    f'[ "$entries" = "{" ".join(sorted(WORK_ENTRIES))} " ] || exit 5; '
    '[ -z "$(ls -A /tmp)" ] && [ -z "$(ls -A /dev/shm)" ] || exit 6; '
    f"echo {RESET_OK}"
)
MEMORY_EVENTS_PATH = "/sys/fs/cgroup/memory.events"
KEEPER_COMMAND = ["sleep", "infinity"]
KILL_LEFTOVERS = ["sh", "-c", "kill -9 -1"]
PYPROJECT = "pyproject.toml"
PYTHON_PIN_FILE = ".python-version"
SETUP_FILES = ("setup.py", "setup.cfg")
TEST_EXTRA_NAMES = ("test", "tests", "testing")
FALLBACK_EXTRA_NAME = "dev"
REQUIREMENTS_DIR = "requirements"
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
SAFE_RELATIVE_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
PYTHON_PIN = re.compile(r"(?:cpython-|python)?(3\.[0-9]{1,2})(?:[.\-].*)?")
PATCH_PROBES = ("0", "99")
GIT_DIR_NAME = ".git"
TAR_MTIME = 946_684_800
PYTEST_OK = 0
PYTEST_TESTS_FAILED = 1
PYTEST_INTERRUPTED = 2
PYTEST_INTERNAL_ERROR = 3
PYTEST_USAGE_ERROR = 4
PYTEST_NO_TESTS = 5
SIGKILL_EXIT_CODES = frozenset({137, -9})
LIVE_BASELINE_STATUSES = frozenset({BaselineStatus.PASSED, BaselineStatus.FAILED})
JUNIT_ROOT_TAGS = frozenset({"testsuites", "testsuite"})
MAX_NODEID_CHARS = 500
STORAGE_RANK = {TestOutcome.FAILED: 0, TestOutcome.ERROR: 0, TestOutcome.SKIPPED: 1, TestOutcome.PASSED: 2}
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
DAEMON_DOWN_MARKERS = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "error during connect",
    "is the docker daemon running",
)
NO_SUCH_CONTAINER = "no such container"
NO_NETWORK = "none"
SEPARATOR = "\t"
STDERR_HEADER = "\n--- stderr ---\n"
MIB = 1024 * 1024


def container_name(run_id: UUID, attempt: str, kind: str | None = None) -> str:
    """Name a container of one run attempt.

    Args:
        run_id: Run the container belongs to.
        attempt: Short hex token that makes the attempt unique (the lease token in the worker).
        kind: Suffix for a second container of the same attempt, such as ``scan``; None for the baseline.

    Returns:
        ``bugproof-sbx-<run_id>-<attempt>``, plus ``-<kind>`` when given.

    Raises:
        ValueError: When the attempt token is not short lowercase hex, or the kind is not 1-10 lowercase letters
            (a programming error).
    """
    if ATTEMPT_PATTERN.fullmatch(attempt) is None:
        raise ValueError("attempt must be 1-32 lowercase hex characters")
    if kind is not None and KIND_PATTERN.fullmatch(kind) is None:
        raise ValueError("kind must be 1-10 lowercase letters")
    name = f"{CONTAINER_PREFIX}{run_id}-{attempt}"
    return f"{name}-{kind}" if kind else name


def container_labels(run_id: UUID, attempt: str, created_epoch: int) -> dict[str, str]:
    """Labels that let the sweeper find a container after a worker crash.

    Args:
        run_id: Run the container belongs to.
        attempt: Attempt token.
        created_epoch: Creation time, in seconds since the epoch.

    Returns:
        Label names and values.
    """
    return {
        LABEL_SANDBOX: "1",
        LABEL_RUN_ID: str(run_id),
        LABEL_ATTEMPT: attempt,
        LABEL_CREATED: str(created_epoch),
    }


def user_spec(uid: int) -> str:
    """Docker ``--user`` value for a UID with the group of the same number.

    Args:
        uid: User and group ID.

    Returns:
        ``uid:uid``.
    """
    return f"{uid}:{uid}"


def build_create_args(
    name: str, labels: dict[str, str], image_ref: str, needs_network: bool, settings: Settings
) -> list[str]:
    """Build the ``docker create`` arguments with every hardening flag.

    The container runs the keeper (``sleep infinity`` under ``--init``) as its own user; install and tests run
    later through ``docker exec`` as the sandbox user. Nothing from the host is mounted and no host variable is
    passed: the repository goes in as a tar stream.

    Args:
        name: Container name.
        labels: Container labels.
        image_ref: Image ID or reference.
        needs_network: Attach the internal install network (through the egress proxy) instead of none.
        settings: Application settings (``sandbox_*``).

    Returns:
        Arguments after the docker binary.
    """
    memory = f"{settings.sandbox_memory_mb}m"
    args = [
        "create",
        "--pull",
        "never",
        "--name",
        name,
        *[part for key, value in sorted(labels.items()) for part in ("--label", f"{key}={value}")],
        "--init",
        "--user",
        user_spec(settings.sandbox_keeper_uid),
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        memory,
        "--memory-swap",
        memory,
        "--cpus",
        f"{settings.sandbox_cpus:g}",
        "--pids-limit",
        str(settings.sandbox_pids_limit),
        "--ulimit",
        f"nofile={settings.sandbox_nofile}:{settings.sandbox_nofile}",
        "--ulimit",
        "core=0",
        "--tmpfs",
        f"/tmp:rw,exec,nosuid,nodev,size={settings.sandbox_tmp_mb}m",
        "--tmpfs",
        f"/work:rw,exec,nosuid,nodev,size={settings.sandbox_work_mb}m,uid={settings.sandbox_uid},"
        f"gid={settings.sandbox_uid},mode=0700",
        "--shm-size",
        f"{settings.sandbox_shm_mb}m",
        "--ipc",
        "private",
        "--cgroupns",
        "private",
        "--hostname",
        "sandbox",
        "--log-driver",
        "none",
        "--network",
        settings.sandbox_install_network if needs_network else "none",
    ]
    if settings.sandbox_runtime is not None:
        args += ["--runtime", settings.sandbox_runtime]
    return [*args, image_ref, *KEEPER_COMMAND]


def build_exec_args(
    name: str,
    argv: list[str],
    settings: Settings,
    workdir: str | None = None,
    env: dict[str, str] | None = None,
    interactive: bool = False,
) -> list[str]:
    """Build ``docker exec`` arguments that run a command as the sandbox user.

    Args:
        name: Container name.
        argv: Command inside the container.
        settings: Application settings (``sandbox_uid``).
        workdir: Working directory inside the container.
        env: Variables we set (never values taken from the host).
        interactive: Keep standard input open (for the repository tar stream).

    Returns:
        Arguments after the docker binary.
    """
    args = ["exec", "--user", user_spec(settings.sandbox_uid)]
    if interactive:
        args.append("--interactive")
    if workdir is not None:
        args += ["--workdir", workdir]
    for key, value in sorted((env or {}).items()):
        args += ["--env", f"{key}={value}"]
    return [*args, name, *argv]


def build_pytest_argv(settings: Settings) -> list[str]:
    """Build the pytest command for the baseline run.

    The repository's own ``addopts`` are kept; we only add the JUnit report, a per-test timeout and switch off
    the cache provider (the root filesystem is read-only and the cache is shared state we do not want).

    Args:
        settings: Application settings (``sandbox_per_test_timeout_s``).

    Returns:
        The command inside the container.
    """
    return [
        VENV_PYTHON,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        f"--junitxml={JUNIT_PATH}",
        "-o",
        "junit_family=xunit2",
        f"--timeout={settings.sandbox_per_test_timeout_s:g}",
        "--timeout-method=signal",
        "--color=no",
        "-q",
        "-rN",
    ]


def install_env(settings: Settings) -> dict[str, str]:
    """Variables for the install step: the egress proxy and a fixed version for builds without git metadata.

    Args:
        settings: Application settings (``sandbox_proxy_url``).

    Returns:
        Variable names and values.
    """
    proxy = settings.sandbox_proxy_url
    return {
        "HTTPS_PROXY": proxy,
        "HTTP_PROXY": proxy,
        "https_proxy": proxy,
        "http_proxy": proxy,
        "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    }


def read_small_text(path: Path, max_bytes: int) -> str | None:
    """Read a small repository file, refusing links, special files and anything over the cap (blocking).

    Args:
        path: File to read.
        max_bytes: Largest size accepted.

    Returns:
        The text, or None when the file is missing, not a regular file, too large or unreadable.
    """
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        return path.read_bytes()[:max_bytes].decode("utf-8", errors="replace")
    except OSError:
        return None


def load_pyproject(repo_dir: Path, settings: Settings) -> dict[str, Any]:
    """Parse the repository's ``pyproject.toml``, treating any problem as "no pyproject".

    Args:
        repo_dir: Checked-out repository.
        settings: Application settings (``sandbox_max_config_bytes``).

    Returns:
        The parsed table, or an empty dict.
    """
    text = read_small_text(repo_dir / PYPROJECT, settings.sandbox_max_config_bytes)
    if text is None:
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def read_python_pin(repo_dir: Path, settings: Settings) -> str | None:
    """Read the ``major.minor`` version from ``.python-version``.

    Args:
        repo_dir: Checked-out repository.
        settings: Application settings (``sandbox_max_config_bytes``).

    Returns:
        Something like ``3.12``, or None when the file is missing or names no CPython 3 version.
    """
    text = read_small_text(repo_dir / PYTHON_PIN_FILE, settings.sandbox_max_config_bytes)
    if not text or not text.strip():
        return None
    match = PYTHON_PIN.fullmatch(text.strip().splitlines()[0].strip())
    return match.group(1) if match else None


def version_allowed(version: str, requires_python: str | None) -> bool:
    """Tell whether a ``major.minor`` line can satisfy a ``requires-python`` specifier.

    The image has one patch release per line, so the line counts when either its first or a late patch release
    matches; an unparsable specifier is ignored.

    Args:
        version: Python line such as ``3.12``.
        requires_python: Specifier from ``pyproject.toml``, or None.

    Returns:
        True when the line is acceptable.
    """
    if not requires_python:
        return True
    try:
        spec = SpecifierSet(requires_python)
    except InvalidSpecifier:
        return True
    return any(spec.contains(Version(f"{version}.{patch}"), prereleases=True) for patch in PATCH_PROBES)


def choose_python(repo_dir: Path, settings: Settings) -> str | None:
    """Pick the Python line to run the repository with.

    Order: the ``.python-version`` pin if the image has it and ``requires-python`` allows it, else the default,
    else the newest line the image has that ``requires-python`` allows.

    Args:
        repo_dir: Checked-out repository.
        settings: Application settings (``sandbox_python_versions``, ``sandbox_default_python``).

    Returns:
        The chosen line, or None when the image has no acceptable Python.
    """
    project = load_pyproject(repo_dir, settings).get("project")
    requires = project.get("requires-python") if isinstance(project, dict) else None
    requires = requires if isinstance(requires, str) else None
    allowed = [v for v in settings.sandbox_python_versions if version_allowed(v, requires)]
    pin = read_python_pin(repo_dir, settings)
    if pin in allowed:
        return pin
    if settings.sandbox_default_python in allowed:
        return settings.sandbox_default_python
    return max(allowed, key=Version) if allowed else None


def is_safe_relative(path: str) -> bool:
    """Tell whether a repository-relative path is safe to pass as a command argument.

    Args:
        path: POSIX path relative to the repository root.

    Returns:
        True for simple paths without ``..``, leading dashes or odd characters.
    """
    return SAFE_RELATIVE_PATH.fullmatch(path) is not None and ".." not in path.split("/")


def is_root_requirements(name: str) -> bool:
    """Tell whether a file in the repository root is a requirements file worth installing for tests.

    Args:
        name: File name.

    Returns:
        True for ``requirements.txt`` and test or dev variants such as ``requirements-test.txt``.
    """
    lowered = name.lower()
    if not lowered.endswith(".txt") or "requirements" not in lowered:
        return False
    return lowered == "requirements.txt" or any(word in lowered for word in ("test", "dev"))


def list_files(folder: Path) -> list[str]:
    """List the regular files of a folder by name, sorted (blocking).

    Args:
        folder: Folder to list.

    Returns:
        File names; empty when the folder is missing or unreadable.
    """
    try:
        return sorted(entry.name for entry in folder.iterdir() if entry.is_file() and not entry.is_symlink())
    except OSError:
        return []


def find_requirement_files(repo_dir: Path) -> list[str]:
    """Find the requirements files to install, as repository-relative paths.

    Root files from ``is_root_requirements``, plus ``requirements/*test*.txt`` (or ``*dev*.txt`` when there is no
    test file there).

    Args:
        repo_dir: Checked-out repository.

    Returns:
        Sorted, safe relative paths.
    """
    found = [name for name in list_files(repo_dir) if is_root_requirements(name)]
    folder = [name for name in list_files(repo_dir / REQUIREMENTS_DIR) if name.lower().endswith(".txt")]
    for word in ("test", "dev"):
        chosen = [f"{REQUIREMENTS_DIR}/{name}" for name in folder if word in name.lower()]
        if chosen:
            found += chosen
            break
    return [path for path in found if is_safe_relative(path)]


def pick_test_names(declared: Iterable[str]) -> list[str]:
    """Choose which declared extras or dependency groups to install for the tests.

    ``dev`` is only a fallback: in many projects it pulls the whole toolchain (docs, type checkers, pre-commit),
    which costs install time and adds code that runs with network on.

    Args:
        declared: Names the project declares.

    Returns:
        The declared names from ``TEST_EXTRA_NAMES``, else ``["dev"]`` when declared, else nothing.
    """
    names = set(declared)
    chosen = [name for name in TEST_EXTRA_NAMES if name in names]
    if chosen:
        return chosen
    return [FALLBACK_EXTRA_NAME] if FALLBACK_EXTRA_NAME in names else []


def project_extras(pyproject: dict[str, Any]) -> list[str]:
    """Test-related extras the project declares.

    Args:
        pyproject: Parsed ``pyproject.toml``.

    Returns:
        Names chosen by ``pick_test_names`` from ``[project.optional-dependencies]``.
    """
    project = pyproject.get("project")
    optional = project.get("optional-dependencies") if isinstance(project, dict) else None
    if not isinstance(optional, dict):
        return []
    return [name for name in pick_test_names(optional) if SAFE_NAME.fullmatch(name)]


def dependency_groups(pyproject: dict[str, Any]) -> list[str]:
    """Test-related PEP 735 dependency groups the project declares.

    Args:
        pyproject: Parsed ``pyproject.toml``.

    Returns:
        Names chosen by ``pick_test_names`` from ``[dependency-groups]``.
    """
    groups = pyproject.get("dependency-groups")
    if not isinstance(groups, dict):
        return []
    return pick_test_names(groups)


def is_installable_project(repo_dir: Path, pyproject: dict[str, Any]) -> bool:
    """Tell whether the repository itself can be installed (``pip install -e .``).

    Args:
        repo_dir: Checked-out repository.
        pyproject: Parsed ``pyproject.toml``.

    Returns:
        True when there is a ``[project]`` or ``[build-system]`` table, or a ``setup.py`` / ``setup.cfg``.
    """
    if isinstance(pyproject.get("project"), dict) or isinstance(pyproject.get("build-system"), dict):
        return True
    return any((repo_dir / name).is_file() for name in SETUP_FILES)


def plan_install(repo_dir: Path, python: str, settings: Settings) -> InstallPlan:
    """Decide how to set up the repository's environment. Only argument lists are built, never shell text.

    Args:
        repo_dir: Checked-out repository.
        python: Chosen Python line.
        settings: Application settings.

    Returns:
        The venv command, plus one ``uv pip install`` command when there is anything to install.
    """
    venv_argv = ["uv", "venv", "--quiet", "--system-site-packages", "--python", python, VENV_DIR]
    pyproject = load_pyproject(repo_dir, settings)
    args: list[str] = []
    sources: list[str] = []
    for path in find_requirement_files(repo_dir):
        args += ["-r", path]
        sources.append(path)
    if is_installable_project(repo_dir, pyproject):
        extras = project_extras(pyproject)
        target = f".[{','.join(extras)}]" if extras else "."
        args += ["--editable", target]
        sources.append(target)
    for group in dependency_groups(pyproject):
        args += ["--group", group]
        sources.append(f"group:{group}")
    if not args:
        return InstallPlan(python=python, venv_argv=venv_argv)
    install_argv = ["uv", "pip", "install", "--python", VENV_PYTHON, *args]
    return InstallPlan(python=python, venv_argv=venv_argv, install_argv=install_argv, sources=sources)


def clean_message(text: str | None, max_chars: int) -> str | None:
    """Make repository-controlled text safe to store: no control characters, length-capped.

    Args:
        text: Raw text.
        max_chars: Longest result.

    Returns:
        The cleaned text, or None when empty.
    """
    if not text:
        return None
    cleaned = CONTROL_CHARS.sub("", text).strip()
    return cleaned[:max_chars] or None


def case_nodeid(case: Element) -> str:
    """Build a pytest-style ID from a JUnit test case.

    Args:
        case: ``testcase`` element.

    Returns:
        ``classname::name``, cleaned and capped at 500 characters.
    """
    classname = case.get("classname") or ""
    name = case.get("name") or ""
    nodeid = f"{classname}::{name}" if classname else name
    return clean_message(nodeid, MAX_NODEID_CHARS) or "<unnamed>"


def case_duration_ms(case: Element) -> int:
    """Read a test case's duration.

    Args:
        case: ``testcase`` element.

    Returns:
        Milliseconds; 0 when the attribute is missing or not a sane number.
    """
    try:
        seconds = float(case.get("time") or 0)
    except ValueError:
        return 0
    if not math.isfinite(seconds) or seconds < 0:
        return 0
    return min(int(seconds * 1000), 2**31 - 1)


def case_outcome(
    case: Element, settings: Settings, keep_details: bool = False
) -> tuple[TestOutcome, str | None, str | None]:
    """Read a test case's outcome, failure message and, when asked, the failure text (pytest's traceback).

    Args:
        case: ``testcase`` element.
        settings: Application settings (``sandbox_max_message_chars``, ``session_details_chars``).
        keep_details: Keep the element text too; only session runs ask, the baseline never stores tracebacks.

    Returns:
        The outcome, the cleaned message and the cleaned details (None for passed tests).
    """
    for tag, outcome in (
        ("failure", TestOutcome.FAILED),
        ("error", TestOutcome.ERROR),
        ("skipped", TestOutcome.SKIPPED),
    ):
        found = case.find(tag)
        if found is not None:
            message = clean_message(found.get("message") or found.text, settings.sandbox_max_message_chars)
            details = clean_details(found.text, settings.session_details_chars) if keep_details else None
            return outcome, message, details
    return TestOutcome.PASSED, None, None


def clean_details(text: str | None, max_chars: int) -> str | None:
    """Make a traceback safe to store: no control characters except newlines and tabs, the end kept when too long.

    Args:
        text: Raw failure text.
        max_chars: Longest result.

    Returns:
        The cleaned text, or None when empty.
    """
    if not text:
        return None
    cleaned = CONTROL_CHARS.sub("", text).strip()
    return cleaned[-max_chars:] or None


def parse_junit(data: bytes, settings: Settings, keep_details: bool = False) -> JunitReport:
    """Parse a JUnit XML report written by code we do not trust.

    DTDs, entities and external references are refused (no billion laughs, no XXE). Every test case is counted,
    but only the first ``sandbox_max_testcases`` are kept.

    Args:
        data: Raw report, already size-checked by the caller.
        settings: Application settings.
        keep_details: Keep each failure's text (session runs only).

    Returns:
        The report with state OK.

    Raises:
        ValueError: When the XML is malformed, uses a DTD or entities, or is not a JUnit report.
    """
    try:
        root = fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except ParseError as exc:
        raise ValueError("malformed JUnit XML") from exc
    if root.tag not in JUNIT_ROOT_TAGS:
        raise ValueError("not a JUnit report")
    tests: list[TestCaseResult] = []
    counts = dict.fromkeys(TestOutcome, 0)
    for case in root.iter("testcase"):
        outcome, message, details = case_outcome(case, settings, keep_details)
        counts[outcome] += 1
        if len(tests) < settings.sandbox_max_testcases:
            tests.append(
                TestCaseResult(
                    nodeid=case_nodeid(case),
                    outcome=outcome,
                    duration_ms=case_duration_ms(case),
                    message=message,
                    details=details,
                )
            )
    return JunitReport(
        state=ReportState.OK,
        tests=tests,
        total=sum(counts.values()),
        passed=counts[TestOutcome.PASSED],
        failed=counts[TestOutcome.FAILED],
        errors=counts[TestOutcome.ERROR],
        skipped=counts[TestOutcome.SKIPPED],
    )


def read_junit(result: ProcessResult | None, settings: Settings, keep_details: bool = False) -> JunitReport:
    """Turn the output of reading the report file into a JunitReport.

    Args:
        result: Output of ``head -c`` on the report inside the container, or None when it could not run.
        settings: Application settings (``sandbox_max_junit_bytes``).
        keep_details: Keep each failure's text (session runs only).

    Returns:
        A report whose state says whether it was missing, too large, invalid or OK.
    """
    if result is None or result.timed_out or result.exit_code != 0:
        return JunitReport(state=ReportState.MISSING)
    if result.stdout.total_bytes > settings.sandbox_max_junit_bytes:
        return JunitReport(state=ReportState.TOO_LARGE)
    try:
        return parse_junit(result.stdout.head, settings, keep_details)
    except ValueError:
        return JunitReport(state=ReportState.INVALID)


def parse_oom_kills(text: str) -> int:
    """Read the ``oom_kill`` counter from a cgroup v2 ``memory.events`` file.

    Args:
        text: File content.

    Returns:
        The counter, or 0 when it is missing.
    """
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill" and parts[1].isdigit():
            return int(parts[1])
    return 0


def classify(test_exit: int | None, timed_out: bool, oom_killed: bool, report: JunitReport) -> BaselineStatus:
    """Decide the baseline status of a finished test run.

    Order matters: our own observations (timeout, OOM, pytest's exit code) come before the report, which the
    repository's code could have written or removed.

    Args:
        test_exit: pytest exit code, or None when it never finished.
        timed_out: The wall-clock limit fired.
        oom_killed: The kernel killed a process for memory during the tests.
        report: Parsed JUnit report.

    Returns:
        The status.
    """
    if timed_out:
        return BaselineStatus.TIMEOUT
    if oom_killed:
        return BaselineStatus.OOM
    if test_exit == PYTEST_NO_TESTS:
        return BaselineStatus.NO_TESTS
    if test_exit in (PYTEST_INTERNAL_ERROR, PYTEST_USAGE_ERROR):
        return BaselineStatus.PYTEST_ERROR
    states = {
        ReportState.MISSING: BaselineStatus.REPORT_MISSING,
        ReportState.TOO_LARGE: BaselineStatus.REPORT_TOO_LARGE,
        ReportState.INVALID: BaselineStatus.REPORT_INVALID,
    }
    if report.state in states:
        return states[report.state]
    if test_exit == PYTEST_INTERRUPTED:
        return BaselineStatus.COLLECTION_ERROR
    if test_exit not in (PYTEST_OK, PYTEST_TESTS_FAILED):
        return BaselineStatus.PYTEST_ERROR
    if test_exit == PYTEST_TESTS_FAILED or report.failed or report.errors:
        return BaselineStatus.FAILED
    return BaselineStatus.PASSED


def iter_repo_files(repo_dir: Path) -> list[tuple[Path, str, os.stat_result]]:
    """List the regular files to copy into the sandbox (blocking).

    ``.git`` folders (any letter case), symlinks and special files are skipped; links are never followed.

    Args:
        repo_dir: Checked-out repository.

    Returns:
        Absolute path, POSIX path relative to the root, and ``lstat`` result, sorted by relative path.
    """
    files: list[tuple[Path, str, os.stat_result]] = []
    for folder, dirnames, filenames in os.walk(repo_dir, followlinks=False):
        dirnames[:] = sorted(
            name for name in dirnames if name.lower() != GIT_DIR_NAME and not os.path.islink(os.path.join(folder, name))
        )
        for name in filenames:
            path = Path(folder) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and name.lower() != GIT_DIR_NAME:
                files.append((path, path.relative_to(repo_dir).as_posix(), info))
    return sorted(files, key=lambda item: item[1])


def build_repo_tar(repo_dir: Path, dest: Path, settings: Settings, include: Callable[[str], bool] | None = None) -> int:
    """Pack the repository into a tar file for the sandbox, without git metadata (blocking).

    Entries are normalized: owner 0, mode 0755 when any execute bit is set, else 0644, and one fixed mtime
    (2000-01-01 UTC). Not 0: build backends such as flit_core zip files with their mtime, and ZIP cannot store
    dates before 1980.

    Args:
        repo_dir: Checked-out repository.
        dest: Tar file to write.
        settings: Application settings (``sandbox_max_repo_mb``, ``max_files``).
        include: Keeps only the files whose relative POSIX path it accepts; all files when None. The limits
            apply to the kept files.

    Returns:
        Number of files packed.

    Raises:
        AppError: REPO_LIMIT_EXCEEDED with reason ``repo_too_large`` or ``too_many_files``.
    """
    files = [entry for entry in iter_repo_files(repo_dir) if include is None or include(entry[1])]
    if len(files) > settings.max_files:
        raise AppError(ErrorCode.REPO_LIMIT_EXCEEDED, "Repository has too many files", {"reason": "too_many_files"})
    if sum(info.st_size for _, _, info in files) > settings.sandbox_max_repo_mb * MIB:
        raise AppError(ErrorCode.REPO_LIMIT_EXCEEDED, "Repository is too large to test", {"reason": "repo_too_large"})
    with tarfile.open(dest, "w", format=tarfile.PAX_FORMAT) as tar:
        for path, relative, info in files:
            entry = tarfile.TarInfo(relative)
            entry.size = info.st_size
            entry.mode = 0o755 if info.st_mode & 0o111 else 0o644
            entry.mtime = TAR_MTIME
            with path.open("rb") as handle:
                tar.addfile(entry, handle)
    return len(files)


def parse_container_lines(text: str) -> list[ContainerInfo]:
    """Parse ``docker ps`` output in our ``name<TAB>run_id<TAB>created<TAB>attempt`` format.

    Args:
        text: Command output.

    Returns:
        One entry per container; unknown or malformed labels become None.
    """
    containers: list[ContainerInfo] = []
    for line in text.splitlines():
        parts = line.strip().split(SEPARATOR)
        if not parts or not parts[0].startswith(CONTAINER_PREFIX):
            continue
        run_id = parts[1] if len(parts) > 1 and parts[1] else None
        created = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
        attempt = parts[3] if len(parts) > 3 and parts[3] else None
        containers.append(ContainerInfo(name=parts[0], run_id=run_id, created_epoch=created, attempt=attempt))
    return containers


def plan_container_cleanup(containers: list[ContainerInfo], now_epoch: int, settings: Settings) -> list[str]:
    """Choose which sandbox containers to remove: those older than ``sandbox_container_max_age_s``.

    A container without a readable creation label is removed too: every container we create has one.

    Args:
        containers: Labelled containers found.
        now_epoch: Current time in seconds since the epoch.
        settings: Application settings.

    Returns:
        Names to remove.
    """
    return [container.name for container in containers if is_too_old(container, now_epoch, settings)]


def is_too_old(container: ContainerInfo, now_epoch: int, settings: Settings) -> bool:
    """Tell whether a sandbox container outlived ``sandbox_container_max_age_s`` (or has no readable age).

    Args:
        container: Labelled container.
        now_epoch: Current time in seconds since the epoch.
        settings: Application settings.

    Returns:
        True when it should be removed on age alone.
    """
    if container.created_epoch is None:
        return True
    return now_epoch - container.created_epoch > settings.sandbox_container_max_age_s


def is_network_isolated(networks_json: str) -> bool:
    """Tell whether a container has no network apart from Docker's ``none`` (loopback only).

    Args:
        networks_json: ``docker inspect --format '{{json .NetworkSettings.Networks}}'`` output.

    Returns:
        True when the container has no network or only ``none``; False otherwise or when unreadable.
    """
    text = networks_json.strip()
    if text in ("", "null", "{}"):
        return True
    try:
        networks = json.loads(text)
    except ValueError:
        return False
    return isinstance(networks, dict) and set(networks) <= {NO_NETWORK}


def is_daemon_down(stderr: str) -> bool:
    """Tell whether docker failed because it cannot reach the daemon.

    Args:
        stderr: Error output of the docker command.

    Returns:
        True when the text matches a known "daemon unreachable" message.
    """
    lowered = stderr.lower()
    return any(marker in lowered for marker in DAEMON_DOWN_MARKERS)


def parse_image_info(text: str, settings: Settings) -> SandboxInfo:
    """Check the sandbox image's metadata against Settings.

    Args:
        text: ``docker image inspect --format '{{json .}}'`` output.
        settings: Application settings (``sandbox_image_*``, ``sandbox_python_versions``).

    Returns:
        The image ID and the Python lines it provides.

    Raises:
        AppError: SANDBOX_FAILED with reason ``image_mismatch`` when labels, versions or the pinned ID differ.
    """
    try:
        data = json.loads(text)
        image_id = str(data["Id"])
        labels = (data.get("Config") or {}).get("Labels") or {}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AppError(
            ErrorCode.SANDBOX_FAILED, "Could not read the sandbox image metadata", {"reason": "image_mismatch"}
        ) from exc
    pythons = tuple(part for part in str(labels.get(LABEL_PYTHONS, "")).split(",") if part)
    problems = []
    if labels.get(LABEL_IMAGE_VERSION) != settings.sandbox_image_version:
        problems.append("image_version")
    if not set(settings.sandbox_python_versions) <= set(pythons):
        problems.append("pythons")
    if settings.sandbox_image_id is not None and settings.sandbox_image_id != image_id:
        problems.append("image_id")
    if problems:
        raise AppError(
            ErrorCode.SANDBOX_FAILED,
            "The sandbox image does not match the settings; rebuild it",
            {"reason": "image_mismatch", "fields": problems},
        )
    return SandboxInfo(image_id=image_id, pythons=pythons)


async def docker(
    args: list[str],
    settings: Settings,
    timeout_s: float | None = None,
    stdin_path: Path | None = None,
    on_timeout: TimeoutHook | None = None,
    head_bytes: int | None = None,
    tail_bytes: int | None = None,
) -> ProcessResult:
    """Run one docker CLI command with bounded time and output.

    Args:
        args: Arguments after the docker binary.
        settings: Application settings (``sandbox_docker_bin``, timeouts, output caps).
        timeout_s: Wall-clock limit; ``sandbox_control_timeout_s`` when None.
        stdin_path: File fed to standard input.
        on_timeout: Called on timeout or cancellation before the CLI is killed.
        head_bytes: Bytes kept from the start of each stream; ``sandbox_output_head_bytes`` when None.
        tail_bytes: Bytes kept from the end of each stream; ``sandbox_output_tail_bytes`` when None.

    Returns:
        The process result.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when docker is missing or the daemon cannot be reached.
    """
    try:
        result = await run_process(
            [settings.sandbox_docker_bin, *args],
            env=clean_env(),
            timeout_s=timeout_s or settings.sandbox_control_timeout_s,
            head_bytes=settings.sandbox_output_head_bytes if head_bytes is None else head_bytes,
            tail_bytes=settings.sandbox_output_tail_bytes if tail_bytes is None else tail_bytes,
            kill_timeout_s=settings.sandbox_control_timeout_s,
            stdin_path=stdin_path,
            on_timeout=on_timeout,
        )
    except FileNotFoundError as exc:
        raise AppError(
            ErrorCode.SANDBOX_UNAVAILABLE, "docker is not installed on the server", {"reason": "docker_missing"}
        ) from exc
    if result.exit_code != 0 and is_daemon_down(capped_text(result.stderr)):
        raise AppError(
            ErrorCode.SANDBOX_UNAVAILABLE, "The Docker daemon is not reachable", {"reason": "daemon_unreachable"}
        )
    return result


async def docker_control(args: list[str], settings: Settings, reason: str, stdin_path: Path | None = None) -> str:
    """Run a docker command that must succeed quickly (create, start, inspect, network, mkdir).

    Args:
        args: Arguments after the docker binary.
        settings: Application settings.
        reason: Error reason when the command fails.
        stdin_path: File fed to standard input.

    Returns:
        Standard output.

    Raises:
        AppError: SANDBOX_UNAVAILABLE on a timeout or an unreachable daemon; SANDBOX_FAILED on any other failure.
    """
    result = await docker(args, settings, stdin_path=stdin_path)
    if result.timed_out:
        raise AppError(
            ErrorCode.SANDBOX_UNAVAILABLE, f"docker {args[0]} timed out", {"reason": "docker_timeout", "step": reason}
        )
    if result.exit_code != 0:
        logger.warning(
            "docker_command_failed",
            extra={"step": reason, "exit_code": result.exit_code, "stderr": capped_text(result.stderr)[-500:]},
        )
        raise AppError(ErrorCode.SANDBOX_FAILED, f"Sandbox step failed: {reason}", {"reason": reason})
    return capped_text(result.stdout).strip()


def remove_container_blocking(name: str, settings: Settings) -> bool:
    """Force-remove a container and its anonymous volumes; SIGKILLs everything still running in it (blocking).

    Never raises, because it runs in cleanup paths and timeout hooks.

    Args:
        name: Container name.
        settings: Application settings.

    Returns:
        True when the container is gone (or never existed).
    """
    try:
        done = subprocess.run(
            [settings.sandbox_docker_bin, "rm", "--force", "--volumes", name],
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=settings.sandbox_control_timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("sandbox_remove_failed", extra={"container": name, "exc_type": type(exc).__name__})
        return False
    stderr = done.stderr.decode(errors="replace").lower()
    if done.returncode != 0 and NO_SUCH_CONTAINER not in stderr:
        logger.warning("sandbox_remove_failed", extra={"container": name, "exit_code": done.returncode})
        return False
    return True


async def remove_container(name: str, settings: Settings) -> bool:
    """Force-remove a container without blocking the event loop, even when the caller is being cancelled.

    Args:
        name: Container name.
        settings: Application settings.

    Returns:
        True when the container is gone.
    """
    return await asyncio.shield(asyncio.to_thread(remove_container_blocking, name, settings))


async def check_sandbox_ready(settings: Settings, require_network: bool = True) -> SandboxInfo:
    """Check that docker works, the image matches Settings and the install network exists and is internal.

    Args:
        settings: Application settings.
        require_network: Also check the install network.

    Returns:
        Image ID and Python lines.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when docker cannot be used; SANDBOX_FAILED with reason ``image_missing``,
            ``image_mismatch``, ``network_missing`` or ``network_not_internal``.
    """
    result = await docker(["image", "inspect", "--format", "{{json .}}", settings.sandbox_image], settings)
    if result.exit_code != 0:
        raise AppError(
            ErrorCode.SANDBOX_FAILED,
            f"Sandbox image {settings.sandbox_image} not found; build it with docker build",
            {"reason": "image_missing"},
        )
    info = parse_image_info(capped_text(result.stdout), settings)
    if require_network:
        network = await docker(
            ["network", "inspect", "--format", "{{.Internal}}", settings.sandbox_install_network], settings
        )
        if network.exit_code != 0:
            raise AppError(
                ErrorCode.SANDBOX_FAILED,
                f"Network {settings.sandbox_install_network} not found; start it with docker compose up -d egress-proxy",
                {"reason": "network_missing"},
            )
        if capped_text(network.stdout).strip() != "true":
            raise AppError(
                ErrorCode.SANDBOX_FAILED, "The install network must be internal", {"reason": "network_not_internal"}
            )
    return info


async def create_and_copy(
    name: str, labels: dict[str, str], image_ref: str, needs_network: bool, tar_path: Path, settings: Settings
) -> None:
    """Create and start a hardened container, then copy the repository tar into ``/work/repo``.

    Args:
        name: Container name.
        labels: Container labels.
        image_ref: Checked image ID.
        needs_network: Attach the install network instead of none.
        tar_path: Repository tar file.
        settings: Application settings.

    Raises:
        AppError: From ``docker_control``.
    """
    await docker_control(build_create_args(name, labels, image_ref, needs_network, settings), settings, "create")
    await docker_control(["start", name], settings, "start")
    await docker_control(
        build_exec_args(name, ["mkdir", "-p", REPO_DIR, OUT_DIR, HOME_DIR], settings), settings, "prepare"
    )
    copy = build_exec_args(
        name,
        ["tar", "-x", "-f", "-", "-C", REPO_DIR, "--no-same-owner", "--no-same-permissions"],
        settings,
        interactive=True,
    )
    await docker_control(copy, settings, "copy_repo", stdin_path=tar_path)


async def start_container(
    name: str, labels: dict[str, str], info: SandboxInfo, plan: InstallPlan, tar_path: Path, settings: Settings
) -> None:
    """Create and start the baseline container, copy the repository in and create its venv.

    Args:
        name: Container name.
        labels: Container labels.
        info: Checked image.
        plan: Install plan (decides whether the install network is attached).
        tar_path: Repository tar file.
        settings: Application settings.

    Raises:
        AppError: From ``docker_control``.
    """
    await create_and_copy(name, labels, info.image_id, plan.needs_network, tar_path, settings)
    await docker_control(build_exec_args(name, plan.venv_argv, settings, workdir=REPO_DIR), settings, "create_venv")


async def install_dependencies(name: str, plan: InstallPlan, settings: Settings) -> ProcessResult | None:
    """Install the repository's dependencies through the egress proxy.

    Args:
        name: Container name.
        plan: Install plan.
        settings: Application settings (``sandbox_install_timeout_s``).

    Returns:
        The install result, or None when there was nothing to install.
    """
    if plan.install_argv is None:
        return None
    args = build_exec_args(name, plan.install_argv, settings, workdir=REPO_DIR, env=install_env(settings))
    hook = partial(remove_container_blocking, name, settings)
    return await docker(args, settings, timeout_s=settings.sandbox_install_timeout_s, on_timeout=hook)


async def isolate(name: str, plan: InstallPlan, settings: Settings) -> None:
    """Cut the network and kill everything the install left running, before any test code runs.

    Args:
        name: Container name.
        plan: Install plan.
        settings: Application settings.

    Raises:
        AppError: SANDBOX_FAILED when the container still has a network afterwards.
    """
    if plan.needs_network:
        await docker_control(["network", "disconnect", settings.sandbox_install_network, name], settings, "disconnect")
    networks = await docker_control(
        ["inspect", "--format", "{{json .NetworkSettings.Networks}}", name], settings, "inspect_network"
    )
    if not is_network_isolated(networks):
        raise AppError(ErrorCode.SANDBOX_FAILED, "Sandbox still has a network", {"reason": "network_not_removed"})
    await docker(build_exec_args(name, KILL_LEFTOVERS, settings), settings)


async def read_oom_kills(name: str, settings: Settings) -> int:
    """Read the container's OOM kill counter.

    Args:
        name: Container name.
        settings: Application settings.

    Returns:
        The counter; 0 when it cannot be read.
    """
    result = await docker(build_exec_args(name, ["cat", MEMORY_EVENTS_PATH], settings), settings)
    return parse_oom_kills(capped_text(result.stdout)) if result.exit_code == 0 else 0


async def run_tests(name: str, settings: Settings) -> ProcessResult:
    """Run pytest inside the container under the wall-clock limit; a timeout removes the whole container.

    Args:
        name: Container name.
        settings: Application settings (``sandbox_test_timeout_s``).

    Returns:
        The pytest result.
    """
    args = build_exec_args(name, build_pytest_argv(settings), settings, workdir=REPO_DIR)
    hook = partial(remove_container_blocking, name, settings)
    return await docker(args, settings, timeout_s=settings.sandbox_test_timeout_s, on_timeout=hook)


async def fetch_junit(name: str, settings: Settings, path: str = JUNIT_PATH, keep_details: bool = False) -> JunitReport:
    """Read the JUnit report out of the container, never more than the cap (``head -c``, not ``cat``).

    Args:
        name: Container name.
        settings: Application settings (``sandbox_max_junit_bytes``).
        path: Report path inside the container.
        keep_details: Keep each failure's text (session runs only).

    Returns:
        The parsed report, or one whose state says what went wrong.
    """
    limit = settings.sandbox_max_junit_bytes + 1
    args = build_exec_args(name, ["head", "-c", str(limit), path], settings)
    result = await docker(args, settings, head_bytes=limit, tail_bytes=0)
    return read_junit(result, settings, keep_details)


def trim_for_storage(report: SandboxReport, max_tests: int) -> SandboxReport:
    """Cap the stored test cases, keeping failures and errors first, then skips, then passes.

    The counts stay exact; only the per-test list is shortened. Failures matter most to the later phases, so they
    are never dropped in favour of passing tests.

    Args:
        report: Baseline report.
        max_tests: Most test cases to keep.

    Returns:
        The report itself when it fits, else a copy with fewer tests (original order kept) and
        ``tests_truncated`` set.
    """
    if len(report.tests) <= max_tests:
        return report
    order = sorted(range(len(report.tests)), key=lambda index: (STORAGE_RANK[report.tests[index].outcome], index))
    kept = sorted(order[:max_tests])
    return report.model_copy(update={"tests": [report.tests[index] for index in kept], "tests_truncated": True})


def combined_output(result: ProcessResult) -> str:
    """Join captured stdout and stderr for the report.

    Args:
        result: Finished process.

    Returns:
        stdout, then stderr under a header when there is any.
    """
    stdout = capped_text(result.stdout)
    stderr = capped_text(result.stderr)
    return stdout + (STDERR_HEADER + stderr if stderr.strip() else "")


def install_report(base: dict[str, Any], result: ProcessResult) -> SandboxReport:
    """Build the report of a run that stopped at the install step.

    Args:
        base: Fields shared by every report of this run.
        result: Install result.

    Returns:
        INSTALL_TIMEOUT or INSTALL_FAILED.
    """
    status = BaselineStatus.INSTALL_TIMEOUT if result.timed_out else BaselineStatus.INSTALL_FAILED
    return SandboxReport(
        **base,
        status=status,
        install_exit_code=result.exit_code,
        install_duration_s=result.duration_s,
        install_output=combined_output(result),
    )


def finished_report(
    base: dict[str, Any], install: ProcessResult | None, tests: ProcessResult, junit: JunitReport, oom_killed: bool
) -> SandboxReport:
    """Build the report of a run that reached the test step.

    Args:
        base: Fields shared by every report of this run.
        install: Install result, if there was an install.
        tests: pytest result.
        junit: Parsed JUnit report.
        oom_killed: The OOM counter grew during the tests.

    Returns:
        The full report.
    """
    return SandboxReport(
        **base,
        status=classify(tests.exit_code, tests.timed_out, oom_killed, junit),
        install_exit_code=install.exit_code if install else None,
        install_duration_s=install.duration_s if install else 0.0,
        install_output=combined_output(install) if install else "",
        test_exit_code=None if tests.timed_out else tests.exit_code,
        test_duration_s=tests.duration_s,
        test_output=combined_output(tests),
        output_bytes=tests.stdout.total_bytes + tests.stderr.total_bytes,
        output_truncated=tests.stdout.truncated or tests.stderr.truncated,
        total=junit.total,
        passed=junit.passed,
        failed=junit.failed,
        errors=junit.errors,
        skipped=junit.skipped,
        tests=junit.tests,
        tests_truncated=junit.truncated,
    )


async def snapshot_repo(name: str, settings: Settings) -> str:
    """Keep a copy of the installed repository inside the container and note when the environment was ready.

    Runs after the network is cut and before any test code. The copy keeps build artifacts the install left in the
    checkout (egg-info, in-place extensions), so every later reset starts from exactly the state the baseline saw.
    The uv cache is dropped: nothing installs after this point.

    Args:
        name: Container name.
        settings: Application settings.

    Returns:
        The container clock at that moment, as ``seconds.nanoseconds`` text, for the tamper check.

    Raises:
        AppError: SANDBOX_FAILED when the copy fails or the clock reading is not a number.
    """
    output = await docker_control(build_exec_args(name, ["sh", "-c", SNAPSHOT_SCRIPT], settings), settings, "snapshot")
    marker = output.splitlines()[-1].strip() if output else ""
    if INSTALLED_AT_PATTERN.fullmatch(marker) is None:
        raise AppError(ErrorCode.SANDBOX_FAILED, "Sandbox step failed: snapshot", {"reason": "snapshot"})
    return marker


async def run_in_container(
    name: str, plan: InstallPlan, base: dict[str, Any], settings: Settings, snapshot: bool = False
) -> tuple[SandboxReport, str | None]:
    """Install, isolate, optionally snapshot, run the tests and collect the results in a started container.

    Args:
        name: Container name.
        plan: Install plan.
        base: Fields shared by every report of this run.
        settings: Application settings.
        snapshot: Keep a copy of the installed repository for a session (``snapshot_repo``).

    Returns:
        The report, and the snapshot time when a snapshot was taken.
    """
    install = await install_dependencies(name, plan, settings)
    if install is not None:
        logger.info("sandbox_install_finished", extra={"exit_code": install.exit_code, "timed_out": install.timed_out})
        if install.timed_out or install.exit_code != 0:
            return install_report(base, install), None
    await isolate(name, plan, settings)
    installed_at = await snapshot_repo(name, settings) if snapshot else None
    oom_before = await read_oom_kills(name, settings)
    tests = await run_tests(name, settings)
    if tests.timed_out:
        return finished_report(base, install, tests, JunitReport(state=ReportState.MISSING), False), None
    oom_killed = tests.exit_code in SIGKILL_EXIT_CODES and await read_oom_kills(name, settings) > oom_before
    junit = await fetch_junit(name, settings)
    return finished_report(base, install, tests, junit, oom_killed), installed_at


@asynccontextmanager
async def open_sandbox_session(
    repo_dir: Path,
    work_dir: Path,
    run_id: UUID,
    attempt: str,
    info: SandboxInfo,
    settings: Settings,
    keep: bool = True,
) -> AsyncIterator[SandboxSession]:
    """Take the baseline in a fresh hardened container and keep that container for later test runs.

    The session is ``live`` only when the baseline reached a real pytest result (passed or failed), the container
    was snapshotted before the tests and the repository's own tests did not change the venv or the snapshot. The
    container is always removed on exit, also when the caller is cancelled or a step fails.

    Args:
        repo_dir: Checked-out repository (read on the host only to plan; never executed here).
        work_dir: Host folder for tar files.
        run_id: Run the container belongs to.
        attempt: Attempt token (lowercase hex).
        info: Result of ``check_sandbox_ready``.
        settings: Application settings.
        keep: Prepare the container for later runs; False for a plain baseline.

    Yields:
        The session; ``session.report`` is the baseline.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when docker cannot be used; SANDBOX_FAILED when a sandbox step breaks.
    """
    name = container_name(run_id, attempt)
    python = await asyncio.to_thread(choose_python, repo_dir, settings)
    base: dict[str, Any] = {"image_id": info.image_id, "container": name, "python": python}
    if python is None:
        yield SandboxSession(
            name=name, image_id=info.image_id, report=SandboxReport(**base, status=BaselineStatus.UNSUPPORTED_PYTHON)
        )
        return
    plan = await asyncio.to_thread(plan_install, repo_dir, python, settings)
    base["install_sources"] = plan.sources
    tar_path = work_dir / "sandbox-input.tar"
    try:
        await asyncio.to_thread(build_repo_tar, repo_dir, tar_path, settings)
    except AppError as exc:
        if exc.code != ErrorCode.REPO_LIMIT_EXCEEDED:
            raise
        logger.info("sandbox_skipped", extra={"reason": exc.details.get("reason")})
        report = SandboxReport(**base, status=BaselineStatus.REPO_TOO_LARGE, reason=exc.details.get("reason"))
        yield SandboxSession(name=name, image_id=info.image_id, report=report)
        return
    labels = container_labels(run_id, attempt, int(time.time()))
    logger.info("sandbox_started", extra={"container": name, "python": python, "network": plan.needs_network})
    try:
        await start_container(name, labels, info, plan, tar_path, settings)
        report, installed_at = await run_in_container(name, plan, base, settings, snapshot=keep)
        logger.info(
            "sandbox_finished",
            extra={
                "status": report.status.value,
                "total": report.total,
                "failed": report.failed,
                "errors": report.errors,
            },
        )
        session = SandboxSession(
            name=name,
            report=report,
            image_id=info.image_id,
            labels=labels,
            plan=plan,
            tar_path=tar_path,
            work_dir=work_dir,
            installed_at=installed_at,
        )
        if keep:
            await activate_session(session, settings)
        yield session
    finally:
        removed = await remove_container(name, settings)
        logger.info("sandbox_removed", extra={"container": name, "removed": removed})


async def activate_session(session: SandboxSession, settings: Settings) -> None:
    """Mark a fresh session usable, or record why it is not.

    Args:
        session: Session whose baseline just finished.
        settings: Application settings.
    """
    if session.report.status not in LIVE_BASELINE_STATUSES or session.installed_at is None:
        session.unusable_reason = f"baseline_{session.report.status.value}"
        return
    await docker(build_exec_args(session.name, KILL_LEFTOVERS, settings), settings)
    changed = await environment_changed(session, settings)
    if changed is not None:
        logger.warning("sandbox_baseline_changed_env", extra={"container": session.name, "reason": changed})
        session.unusable_reason = "baseline_changed_env"
        return
    session.live = True


async def run_baseline(
    repo_dir: Path, work_dir: Path, run_id: UUID, attempt: str, info: SandboxInfo, settings: Settings
) -> SandboxReport:
    """Install the repository's dependencies and run its tests in a fresh hardened container.

    The container is always removed, also when this task is cancelled or a step fails.

    Args:
        repo_dir: Checked-out repository (read on the host only to plan; never executed here).
        work_dir: Host folder for the repository tar file.
        run_id: Run the container belongs to.
        attempt: Attempt token (lowercase hex).
        info: Result of ``check_sandbox_ready``.
        settings: Application settings.

    Returns:
        The baseline report.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when docker cannot be used; SANDBOX_FAILED when a sandbox step breaks.
    """
    async with open_sandbox_session(repo_dir, work_dir, run_id, attempt, info, settings, keep=False) as session:
        return session.report


async def environment_changed(session: SandboxSession, settings: Settings) -> str | None:
    """Tell whether anything changed the venv or the repository snapshot since they were made.

    Uses the change time (ctime), which code inside the container cannot set back, so ``touch -d`` cannot hide a
    change. A file that could not be checked counts as changed.

    Args:
        session: Session with ``installed_at``.
        settings: Application settings.

    Returns:
        None when nothing changed, else a short reason.
    """
    argv = ["find", VENV_DIR, SNAPSHOT_DIR, "-newerct", f"@{session.installed_at}", "-print", "-quit"]
    result = await docker(build_exec_args(session.name, argv, settings), settings)
    if result.timed_out or result.exit_code != 0:
        return "check_failed"
    return "changed" if capped_text(result.stdout).strip() else None


async def reset_workspace(session: SandboxSession, settings: Settings) -> bool:
    """Kill leftovers and put ``/work`` back to the snapshot: a fresh repo, empty out and home, no uv cache, empty
    ``/tmp`` and ``/dev/shm``, and nothing else in ``/work`` but the venv and the snapshot.

    Args:
        session: Live session.
        settings: Application settings.

    Returns:
        True when the reset worked and the layout checked out.
    """
    await docker(build_exec_args(session.name, KILL_LEFTOVERS, settings), settings)
    result = await docker(build_exec_args(session.name, ["sh", "-c", RESET_SCRIPT], settings), settings)
    ok = not result.timed_out and result.exit_code == 0 and capped_text(result.stdout).strip().endswith(RESET_OK)
    if not ok:
        logger.warning("sandbox_reset_failed", extra={"container": session.name, "exit_code": result.exit_code})
    return ok


def safe_session_path(path: str) -> bool:
    """Tell whether a path may be written into the session's repository.

    Args:
        path: Relative path from the agent.

    Returns:
        True for a plain relative path without ``..``, ``.git`` or hidden parts.
    """
    parts = path.split("/")
    return (
        SAFE_RELATIVE_PATH.fullmatch(path) is not None
        and all(part and not part.startswith(".") for part in parts)
        and GIT_DIR_NAME not in parts
    )


def build_files_tar(files: dict[str, str], dest: Path) -> None:
    """Write text files into a tar for ``docker exec ... tar -x`` (blocking).

    Members get the current time, not ``TAR_MTIME``: a patched source file must never match a cached ``.pyc`` of
    the original by modification time and size.

    Args:
        files: Relative path to UTF-8 text.
        dest: Tar file to write.

    Raises:
        ValueError: When a path is not safe (callers validate first; this is a programming error).
    """
    now = int(time.time())
    with tarfile.open(dest, "w", format=tarfile.PAX_FORMAT) as archive:
        for path, text in sorted(files.items()):
            if not safe_session_path(path):
                raise ValueError(f"unsafe session path: {path!r}")
            data = text.encode("utf-8")
            member = tarfile.TarInfo(path)
            member.size = len(data)
            member.mode = 0o644
            member.mtime = now
            archive.addfile(member, io.BytesIO(data))


async def write_session_files(session: SandboxSession, files: dict[str, str], settings: Settings) -> None:
    """Copy text files into the session's repository.

    Args:
        session: Live session.
        files: Relative path to text.
        settings: Application settings.

    Raises:
        AppError: SANDBOX_FAILED when the copy fails.
    """
    if not files or session.work_dir is None:
        return
    tar_path = session.work_dir / f"session-files-{session.execs}.tar"
    await asyncio.to_thread(build_files_tar, files, tar_path)
    try:
        copy = build_exec_args(
            session.name,
            ["tar", "-x", "-f", "-", "-C", REPO_DIR, "--no-same-owner", "--no-same-permissions"],
            settings,
            interactive=True,
        )
        await docker_control(copy, settings, "copy_files", stdin_path=tar_path)
    finally:
        await asyncio.to_thread(tar_path.unlink, True)


def build_session_pytest_argv(
    settings: Settings, timeout_s: float, targets: list[str], per_test_timeout_s: float | None = None
) -> list[str]:
    """Build the pytest command of one session run, killed inside the container when it overruns.

    Args:
        settings: Application settings.
        timeout_s: Wall-clock limit of the whole run.
        targets: Test files or node IDs; empty for the whole suite.
        per_test_timeout_s: pytest-timeout limit per test; ``timeout_s`` when None.

    Returns:
        The command inside the container.
    """
    pytest_argv = [
        VENV_PYTHON,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        f"--junitxml={SESSION_JUNIT_PATH}",
        "-o",
        "junit_family=xunit2",
        f"--timeout={per_test_timeout_s or timeout_s:g}",
        "--timeout-method=signal",
        "--color=no",
        "-q",
        "-rN",
        *targets,
    ]
    return ["timeout", "-s", "KILL", f"{timeout_s + settings.sandbox_control_timeout_s:g}", *pytest_argv]


async def rebuild_session(session: SandboxSession, settings: Settings) -> None:
    """Replace a tainted container with a fresh one: copy in, install, cut the network, snapshot. No baseline.

    Args:
        session: Tainted session.
        settings: Application settings (``session_max_rebuilds``).
    """
    if session.plan is None or session.tar_path is None or session.rebuilds >= settings.session_max_rebuilds:
        session.live = False
        session.unusable_reason = "rebuild_limit"
        return
    session.rebuilds += 1
    logger.warning("sandbox_session_rebuild", extra={"container": session.name, "rebuilds": session.rebuilds})
    await remove_container(session.name, settings)
    info = SandboxInfo(image_id=session.image_id, pythons=(session.plan.python,))
    await start_container(session.name, session.labels, info, session.plan, session.tar_path, settings)
    install = await install_dependencies(session.name, session.plan, settings)
    if install is not None and (install.timed_out or install.exit_code != 0):
        session.live = False
        session.unusable_reason = "rebuild_install_failed"
        return
    await isolate(session.name, session.plan, settings)
    session.installed_at = await snapshot_repo(session.name, settings)
    session.tainted = False


async def ensure_clean(session: SandboxSession, settings: Settings) -> bool:
    """Make the session ready for the next run: rebuild it when tainted, then reset its workspace.

    A reset that fails taints the session and gets one rebuild.

    Args:
        session: Session.
        settings: Application settings.

    Returns:
        True when the workspace is clean; False when the session can no longer be used.
    """
    for _ in range(2):
        if session.tainted:
            await rebuild_session(session, settings)
        if not session.live:
            return False
        if await reset_workspace(session, settings):
            return True
        session.tainted = True
    return False


async def exec_in_session(
    session: SandboxSession,
    files: dict[str, str],
    targets: list[str],
    timeout_s: float,
    settings: Settings,
    per_test_timeout_s: float | None = None,
) -> SessionExec | None:
    """Run pytest once in the session, on a workspace reset to the snapshot, then check for tampering.

    Runs are serialized per session. Before each run the workspace is reset; after it every process is killed and
    the venv and snapshot are checked by change time. A run that changed them comes back ``tampered`` and the
    session is rebuilt before the next run.

    Args:
        session: Live session.
        files: Files to add to or replace in the repository first (relative path to text).
        targets: Test files or node IDs; empty for the whole suite.
        timeout_s: Wall-clock limit of this run.
        settings: Application settings.
        per_test_timeout_s: Limit per test; ``timeout_s`` when None.

    Returns:
        The run's result, or None when the session can no longer be used.

    Raises:
        AppError: SANDBOX_UNAVAILABLE or SANDBOX_FAILED when docker breaks.
    """
    async with session.lock:
        if not await ensure_clean(session, settings):
            return None
        session.execs += 1
        await write_session_files(session, files, settings)
        argv = build_session_pytest_argv(settings, timeout_s, targets, per_test_timeout_s)
        args = build_exec_args(session.name, argv, settings, workdir=REPO_DIR)
        result = await docker(args, settings, timeout_s=timeout_s + 2 * settings.sandbox_control_timeout_s)
        timed_out = result.timed_out or result.exit_code in SIGKILL_EXIT_CODES
        junit = await fetch_junit(session.name, settings, SESSION_JUNIT_PATH, keep_details=True)
        await docker(build_exec_args(session.name, KILL_LEFTOVERS, settings), settings)
        changed = await environment_changed(session, settings)
        if changed is not None:
            session.tainted = True
            logger.warning("sandbox_session_tampered", extra={"container": session.name, "reason": changed})
        return SessionExec(
            exit_code=None if result.timed_out else result.exit_code,
            timed_out=timed_out,
            duration_s=result.duration_s,
            output=combined_output(result),
            output_truncated=result.stdout.truncated or result.stderr.truncated,
            junit=junit,
            tampered=changed is not None,
            tamper_reason=changed,
        )


async def list_sandbox_containers(settings: Settings) -> list[ContainerInfo]:
    """List every container carrying the sandbox label, running or not.

    Args:
        settings: Application settings.

    Returns:
        Parsed entries.

    Raises:
        AppError: From ``docker_control``.
    """
    labels = [LABEL_RUN_ID, LABEL_CREATED, LABEL_ATTEMPT]
    template = SEPARATOR.join(["{{.Names}}", *[f'{{{{.Label "{label}"}}}}' for label in labels]])
    output = await docker_control(
        ["ps", "--all", "--filter", f"label={LABEL_SANDBOX}=1", "--format", template], settings, "list_containers"
    )
    return parse_container_lines(output)


async def sweep_containers(settings: Settings, now_epoch: int | None = None) -> int:
    """Remove sandbox containers left behind by a crashed worker.

    Args:
        settings: Application settings (``sandbox_container_max_age_s``).
        now_epoch: Current time; the real clock when None.

    Returns:
        Number of containers removed.

    Raises:
        AppError: From ``docker_control``.
    """
    containers = await list_sandbox_containers(settings)
    doomed = plan_container_cleanup(containers, int(time.time()) if now_epoch is None else now_epoch, settings)
    removed = 0
    for name in doomed:
        removed += await remove_container(name, settings)
    if removed:
        logger.warning("sandbox_containers_swept", extra={"count": removed})
    return removed
