import asyncio
import ctypes
import logging
import os
import random
import re
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Callable
from ctypes import wintypes
from functools import cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.core.errors import RETRY_AFTER_DETAIL, AppError, ErrorCode
from app.repos.model import InspectionWarning, RepoInspection, RepoMetadata, RepoRef, ResolvedRepo, TreeStats

logger = logging.getLogger(__name__)

GITHUB_URL_PATTERN = re.compile(
    r"^https://github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<name>[A-Za-z0-9._-]{1,100}?)"
    r"(?:\.git)?"
    r"(?:/tree/(?P<ref>[A-Za-z0-9._/-]{1,200}?))?"
    r"/?$"
)
REF_PATTERN = re.compile(r"[A-Za-z0-9._/-]{1,200}")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
GIT_SHORT_NAME_PATTERN = re.compile(r"git~\d+")
DEPENDENCY_FILES = {"requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "poetry.lock", "uv.lock"}
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
RATE_LIMIT_STATUS = {403, 429}
GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_LFS_SKIP_SMUDGE": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GCM_INTERACTIVE": "never",
}
GIT_SAFE_CONFIG = ["-c", "core.symlinks=false", "-c", "protocol.file.allow=never", "-c", "core.autocrlf=false"]
HIDDEN_ENV_PREFIX = "BUGPROOF_"
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
DELETE_FUNCTIONS = (os.unlink, os.remove, os.rmdir)


def is_valid_ref(ref: str) -> bool:
    """Check a branch, tag or SHA against a strict subset of git's ref name rules.

    Args:
        ref: Candidate ref.

    Returns:
        True when the ref is safe to use in an API path and a git command.
    """
    return (
        REF_PATTERN.fullmatch(ref) is not None
        and not ref.startswith(("-", "/", "."))
        and not ref.endswith(("/", ".", ".lock"))
        and ".." not in ref
        and "//" not in ref
        and "/." not in ref
    )


def parse_repo_url(repo_url: str, ref: str | None = None) -> RepoRef:
    """Parse and validate a public GitHub repository URL.

    Args:
        repo_url: URL such as https://github.com/owner/repo or https://github.com/owner/repo/tree/branch.
        ref: Optional branch, tag or SHA that overrides any ref found in the URL.

    Returns:
        RepoRef with owner, repository name and optional ref.

    Raises:
        AppError: INVALID_REPO_URL when the URL or the ref is invalid.
    """
    match = GITHUB_URL_PATTERN.match(repo_url.strip())
    if match is None or match["name"] in {".", ".."}:
        raise AppError(
            ErrorCode.INVALID_REPO_URL, "Expected a URL like https://github.com/<owner>/<repo>", {"field": "repo_url"}
        )
    chosen_ref = ref if ref is not None else match["ref"]
    if chosen_ref is not None and not is_valid_ref(chosen_ref):
        raise AppError(ErrorCode.INVALID_REPO_URL, "Invalid branch, tag or commit reference", {"field": "ref"})
    return RepoRef(owner=match["owner"], name=match["name"], ref=chosen_ref)


def repo_api_path(repo: RepoRef, *segments: str) -> str:
    """Build a GitHub API path for a repository with every part percent-encoded.

    Validation already rejects unsafe refs; encoding is a second layer, so a ref can never add a query
    string, a fragment or another path segment.

    Args:
        repo: Repository reference.
        *segments: Extra path parts, for example "commits" and a ref. Slashes inside a part are kept.

    Returns:
        Path such as /repos/owner/name/commits/main.
    """
    parts = [quote(repo.owner, safe=""), quote(repo.name, safe=""), *(quote(segment, safe="/") for segment in segments)]
    return "/repos/" + "/".join(parts)


def build_github_client(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """Create the shared GitHub API client, opened once at application startup.

    Args:
        settings: Application settings.
        transport: Optional transport; tests pass an httpx.MockTransport.

    Returns:
        Configured httpx.AsyncClient.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"bugproof/{settings.app_version}",
    }
    if settings.github_token is not None:
        headers["Authorization"] = f"Bearer {settings.github_token.get_secret_value()}"
    return httpx.AsyncClient(
        base_url=settings.github_api_url,
        headers=headers,
        timeout=httpx.Timeout(settings.http_timeout_s),
        limits=httpx.Limits(
            max_connections=settings.github_max_connections,
            max_keepalive_connections=settings.github_max_keepalive,
        ),
        transport=transport,
    )


def is_primary_rate_limit(response: httpx.Response) -> bool:
    """Tell whether GitHub's hourly request quota is used up.

    Args:
        response: Response from the GitHub API.

    Returns:
        True for a 403 or 429 with ``x-ratelimit-remaining: 0``.
    """
    return response.status_code in RATE_LIMIT_STATUS and response.headers.get("x-ratelimit-remaining") == "0"


def parse_retry_after(response: httpx.Response) -> float | None:
    """Read the Retry-After header that GitHub sends with secondary rate limits.

    Args:
        response: Response from the GitHub API.

    Returns:
        Seconds to wait, or None when the header is missing or not a number of seconds.
    """
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def jittered_backoff(attempt: int, base_s: float, max_s: float) -> float:
    """Exponential backoff with jitter, so many clients do not retry at the same moment.

    Args:
        attempt: Zero-based attempt number that just failed.
        base_s: Delay ceiling for the first retry.
        max_s: Largest delay ceiling.

    Returns:
        Seconds to wait, between half and all of ``min(max_s, base_s * 2**attempt)``.
    """
    ceiling = min(max_s, base_s * 2**attempt)
    return ceiling * random.uniform(0.5, 1.0)


def backoff_delay(attempt: int, settings: Settings) -> float:
    """Backoff between GitHub API retries (``http_backoff_*`` settings).

    Args:
        attempt: Zero-based attempt number that just failed.
        settings: Application settings.

    Returns:
        Seconds to sleep.
    """
    return jittered_backoff(attempt, settings.http_backoff_base_s, settings.http_backoff_max_s)


def rate_limited_error(response: httpx.Response, repo: RepoRef, now: float) -> AppError:
    """Build the error for an exhausted GitHub rate limit, telling the client when to retry.

    Args:
        response: Rate-limited response.
        repo: Repository being requested.
        now: Current Unix time in seconds.

    Returns:
        AppError GITHUB_RATE_LIMITED with ``reset_at`` and ``retry_after_s`` in the details.
    """
    reset_header = response.headers.get("x-ratelimit-reset", "")
    reset_at = int(reset_header) if reset_header.isdigit() else None
    retry_after = parse_retry_after(response)
    if retry_after is not None:
        wait_s = int(retry_after)
    elif reset_at is not None:
        wait_s = max(1, reset_at - int(now))
    else:
        wait_s = 60
    return AppError(
        ErrorCode.GITHUB_RATE_LIMITED,
        "GitHub rate limit reached, try again later",
        {"repo": repo.full_name, "reset_at": reset_at, RETRY_AFTER_DETAIL: wait_s},
    )


def raise_for_github_error(response: httpx.Response, repo: RepoRef) -> None:
    """Translate a GitHub API error response into an AppError.

    Args:
        response: Response from the GitHub API.
        repo: Repository being requested.

    Raises:
        AppError: REPO_NOT_FOUND for 404 and 422, GITHUB_RATE_LIMITED for rate limits, UPSTREAM_FAILED otherwise.
    """
    if response.is_success:
        return
    if response.status_code in {404, 422}:
        raise AppError(
            ErrorCode.REPO_NOT_FOUND,
            f"Repository or ref not found or not public: {repo.full_name}",
            {"repo": repo.full_name, "ref": repo.ref},
        )
    if is_primary_rate_limit(response) or response.status_code == 429 or parse_retry_after(response) is not None:
        raise rate_limited_error(response, repo, time.time())
    logger.warning("github_api_error", extra={"repo": repo.full_name, "upstream_status": response.status_code})
    raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub API request failed", {"upstream_status": response.status_code})


def should_retry(response: httpx.Response) -> bool:
    """Decide whether a GitHub error is transient.

    Args:
        response: Failed response.

    Returns:
        True for 429 and 5xx, and for a 403 that carries Retry-After (secondary rate limit).
    """
    if is_primary_rate_limit(response):
        return False
    if response.status_code in RETRYABLE_STATUS:
        return True
    return response.status_code == 403 and parse_retry_after(response) is not None


async def github_get(
    client: httpx.AsyncClient,
    path: str,
    repo: RepoRef,
    settings: Settings,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """GET a GitHub API path, retrying transient failures with exponential backoff.

    The hourly (primary) rate limit fails at once, because its reset can be up to an hour away.
    A Retry-After longer than ``http_backoff_max_s`` also fails at once instead of blocking the request.

    Args:
        client: Shared GitHub API client.
        path: API path, for example /repos/owner/name.
        repo: Repository being requested, used for errors and logs.
        settings: Application settings.
        headers: Extra request headers.
        params: Query parameters.

    Returns:
        Successful httpx.Response.

    Raises:
        AppError: REPO_NOT_FOUND, GITHUB_RATE_LIMITED or UPSTREAM_FAILED.
    """
    for attempt in range(settings.http_max_retries + 1):
        is_last = attempt == settings.http_max_retries
        try:
            response = await client.get(path, headers=headers, params=params)
        except httpx.TransportError as exc:
            logger.warning(
                "github_transport_error",
                extra={"repo": repo.full_name, "attempt": attempt, "error": type(exc).__name__},
            )
            if is_last:
                raise AppError(ErrorCode.UPSTREAM_FAILED, "Could not reach GitHub", {"reason": "transport"}) from exc
            await asyncio.sleep(backoff_delay(attempt, settings))
            continue
        if response.is_success:
            return response
        if is_last or not should_retry(response):
            raise_for_github_error(response, repo)
        retry_after = parse_retry_after(response)
        if retry_after is not None and retry_after > settings.http_backoff_max_s:
            raise rate_limited_error(response, repo, time.time())
        logger.warning(
            "github_retry",
            extra={"repo": repo.full_name, "attempt": attempt, "upstream_status": response.status_code},
        )
        await asyncio.sleep(retry_after if retry_after is not None else backoff_delay(attempt, settings))
    raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub API request failed")


async def fetch_repo_metadata(client: httpx.AsyncClient, repo: RepoRef, settings: Settings) -> RepoMetadata:
    """Fetch repository metadata from the GitHub REST API.

    Args:
        client: Shared GitHub API client.
        repo: Parsed repository reference.
        settings: Application settings.

    Returns:
        RepoMetadata for the repository.

    Raises:
        AppError: When the repository is missing, private, rate limited, or GitHub fails or answers unexpectedly.
    """
    response = await github_get(client, repo_api_path(repo), repo, settings)
    try:
        data = response.json()
        return RepoMetadata(
            full_name=data["full_name"],
            default_branch=data["default_branch"],
            is_private=data["private"],
            is_archived=data["archived"],
            is_fork=data["fork"],
            size_kb=data["size"],
            primary_language=data.get("language"),
            clone_url=data["clone_url"],
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned unexpected repository data") from exc


async def resolve_commit_sha(client: httpx.AsyncClient, repo: RepoRef, ref: str, settings: Settings) -> str:
    """Resolve a branch, tag or SHA to the exact commit SHA so every run is pinned and reproducible.

    Args:
        client: Shared GitHub API client.
        repo: Parsed repository reference.
        ref: Branch, tag or commit SHA.
        settings: Application settings.

    Returns:
        40-character commit SHA.

    Raises:
        AppError: REPO_NOT_FOUND when the ref does not exist, UPSTREAM_FAILED for an invalid SHA.
    """
    response = await github_get(
        client,
        repo_api_path(repo, "commits", ref),
        repo,
        settings,
        headers={"Accept": "application/vnd.github.sha"},
    )
    sha = response.text.strip()
    if not SHA_PATTERN.match(sha):
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an invalid commit SHA")
    return sha


def is_test_path(path: PurePosixPath) -> bool:
    """Tell whether a Python file is a test file, using pytest's usual naming and folder conventions.

    Args:
        path: Repository-relative POSIX path of a Python file.

    Returns:
        True when the file sits in a ``tests``/``test`` folder or is named ``test_*.py`` or ``*_test.py``.
    """
    return "tests" in path.parts or "test" in path.parts or path.name.startswith("test_") or path.stem.endswith("_test")


def summarize_tree(entries: list[dict], truncated: bool) -> TreeStats:
    """Compute file statistics from a recursive Git tree listing.

    Args:
        entries: Items from the GitHub Git Trees API.
        truncated: Whether GitHub truncated the listing.

    Returns:
        TreeStats describing the repository contents.
    """
    blobs = [entry for entry in entries if entry.get("type") == "blob"]
    paths = [PurePosixPath(entry["path"]) for entry in blobs]
    python_paths = [path for path in paths if path.suffix == ".py"]
    test_files = [path for path in python_paths if is_test_path(path)]
    return TreeStats(
        total_files=len(blobs),
        total_bytes=sum(entry.get("size", 0) for entry in blobs),
        python_files=len(python_paths),
        test_files=len(test_files),
        has_ci_workflows=any(str(path).startswith(".github/workflows/") for path in paths),
        dependency_files=sorted(str(path) for path in paths if path.name in DEPENDENCY_FILES and len(path.parts) <= 2),
        truncated=truncated,
    )


async def fetch_tree_stats(client: httpx.AsyncClient, repo: RepoRef, commit_sha: str, settings: Settings) -> TreeStats:
    """List every file at a commit in one API call, without downloading any file content.

    Args:
        client: Shared GitHub API client.
        repo: Parsed repository reference.
        commit_sha: Pinned commit SHA.
        settings: Application settings.

    Returns:
        TreeStats for the commit.

    Raises:
        AppError: When GitHub fails or answers unexpectedly.
    """
    response = await github_get(
        client, repo_api_path(repo, "git", "trees", commit_sha), repo, settings, params={"recursive": "1"}
    )
    try:
        data = response.json()
        return summarize_tree(data.get("tree", []), bool(data.get("truncated", False)))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an unexpected file tree") from exc


def find_limit_problems(metadata: RepoMetadata, stats: TreeStats, settings: Settings) -> list[str]:
    """List every v1 limit a repository breaks.

    Args:
        metadata: Repository metadata.
        stats: File statistics at the pinned commit.
        settings: Application settings.

    Returns:
        Human-readable problems; empty when the repository is supported.
    """
    problems: list[str] = []
    if metadata.is_private:
        problems.append("private repositories are not supported yet")
    if stats.truncated or stats.total_files > settings.max_files:
        problems.append(f"too many files (limit {settings.max_files})")
    if stats.total_bytes > settings.max_repo_size_mb * 1024 * 1024:
        problems.append(f"repository is larger than {settings.max_repo_size_mb} MB")
    if stats.python_files == 0:
        problems.append("no Python files found; v1 supports Python repositories only")
    return problems


def enforce_limits(metadata: RepoMetadata, stats: TreeStats, settings: Settings) -> None:
    """Reject repositories that v1 does not support before anything is downloaded.

    Args:
        metadata: Repository metadata.
        stats: File statistics at the pinned commit.
        settings: Application settings.

    Raises:
        AppError: REPO_LIMIT_EXCEEDED with every broken limit in ``details["problems"]``.
    """
    problems = find_limit_problems(metadata, stats, settings)
    if problems:
        raise AppError(
            ErrorCode.REPO_LIMIT_EXCEEDED, "Repository is not supported: " + "; ".join(problems), {"problems": problems}
        )


def collect_warnings(metadata: RepoMetadata, stats: TreeStats) -> list[InspectionWarning]:
    """List things that do not block a run but that the user should know about.

    Args:
        metadata: Repository metadata.
        stats: File statistics at the pinned commit.

    Returns:
        Warnings in a stable order.
    """
    warnings: list[InspectionWarning] = []
    if stats.test_files == 0:
        warnings.append(InspectionWarning.NO_TEST_FILES)
    if not stats.dependency_files:
        warnings.append(InspectionWarning.NO_DEPENDENCY_FILES)
    if metadata.is_archived:
        warnings.append(InspectionWarning.ARCHIVED)
    return warnings


async def resolve_repo(client: httpx.AsyncClient, repo_url: str, ref: str | None, settings: Settings) -> ResolvedRepo:
    """Validate a repository URL and pin the ref to a commit: two cheap GitHub calls (metadata, ref to SHA).

    Args:
        client: Shared GitHub API client.
        repo_url: GitHub repository URL from the user.
        ref: Optional branch, tag or commit SHA.
        settings: Application settings.

    Returns:
        ResolvedRepo with metadata, the chosen ref and the pinned commit SHA.

    Raises:
        AppError: When the URL is invalid, the repository is unavailable or GitHub fails.
    """
    repo = parse_repo_url(repo_url, ref)
    metadata = await fetch_repo_metadata(client, repo, settings)
    chosen_ref = repo.ref or metadata.default_branch
    commit_sha = await resolve_commit_sha(client, repo, chosen_ref, settings)
    return ResolvedRepo(repo=repo, metadata=metadata, ref=chosen_ref, commit_sha=commit_sha)


async def check_repo_tree(client: httpx.AsyncClient, resolved: ResolvedRepo, settings: Settings) -> RepoInspection:
    """List the pinned commit's files (one recursive tree call, the heaviest) and enforce the size limits.

    Args:
        client: Shared GitHub API client.
        resolved: Result of ``resolve_repo``.
        settings: Application settings.

    Returns:
        RepoInspection with file statistics and warnings.

    Raises:
        AppError: REPO_LIMIT_EXCEEDED when a limit is broken; GitHub errors.
    """
    stats = await fetch_tree_stats(client, resolved.repo, resolved.commit_sha, settings)
    enforce_limits(resolved.metadata, stats, settings)
    warnings = collect_warnings(resolved.metadata, stats)
    logger.info(
        "repo_inspected",
        extra={
            "repo": resolved.metadata.full_name,
            "ref": resolved.ref,
            "sha": resolved.commit_sha[:12],
            "files": stats.total_files,
            "warnings": [warning.value for warning in warnings],
        },
    )
    return RepoInspection(
        metadata=resolved.metadata, ref=resolved.ref, commit_sha=resolved.commit_sha, stats=stats, warnings=warnings
    )


async def inspect_repo(client: httpx.AsyncClient, repo_url: str, ref: str | None, settings: Settings) -> RepoInspection:
    """Validate a repository URL and inspect it through the GitHub API without cloning.

    Args:
        client: Shared GitHub API client.
        repo_url: GitHub repository URL from the user.
        ref: Optional branch, tag or commit SHA.
        settings: Application settings.

    Returns:
        RepoInspection with metadata, the pinned commit SHA, file statistics and warnings.

    Raises:
        AppError: When the URL is invalid, the repository is unavailable, GitHub fails or a limit is broken.
    """
    return await check_repo_tree(client, await resolve_repo(client, repo_url, ref, settings), settings)


def build_git_env() -> dict[str, str]:
    """Build the environment for git: the process environment without BugProof settings, plus safety flags.

    Returns:
        Environment mapping for subprocess.run.
    """
    inherited = {key: value for key, value in os.environ.items() if not key.upper().startswith(HIDDEN_ENV_PREFIX)}
    return {**inherited, **GIT_ENV}


def git_process_options() -> dict[str, Any]:
    """Start git in its own process group, so git and every helper it spawns can be killed together.

    Returns:
        ``creationflags=CREATE_NEW_PROCESS_GROUP`` on Windows, ``start_new_session=True`` elsewhere.
    """
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


@cache
def windows_kernel32() -> Any:
    """Load kernel32 with exact handle types, so 64-bit handles are not truncated to 32-bit ints.

    Returns:
        The kernel32 library with the Job Object functions typed.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def create_kill_group(pid: int) -> int | None:
    """On Windows, put a new process into its own Job Object.

    Every process it starts later joins the same job, whatever its parent PID says (MSYS tools such as ``sh``
    and ``sleep`` break the parent chain that ``taskkill /T`` follows), so ``TerminateJobObject`` kills them all.

    Args:
        pid: Process ID of the new git process.

    Returns:
        The job handle, or None on other systems or when the job could not be set up (``taskkill`` is used then).
    """
    if os.name != "nt":
        return None
    kernel32 = windows_kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    process = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    assigned = bool(process) and bool(kernel32.AssignProcessToJobObject(job, process))
    if process:
        kernel32.CloseHandle(process)
    if not assigned:
        kernel32.CloseHandle(job)
        logger.warning("job_object_unavailable", extra={"pid": pid, "error": ctypes.get_last_error()})
        return None
    return job


def close_kill_group(job: int | None) -> None:
    """Release a Job Object handle; processes still in the job keep running.

    Args:
        job: Handle from ``create_kill_group``, or None.
    """
    if job is not None:
        windows_kernel32().CloseHandle(job)


def start_git(args: list[str], cwd: Path, settings: Settings) -> tuple[subprocess.Popen[bytes], int | None]:
    """Launch one git command without a shell and without interactive prompts, in a group that can be killed whole.

    Args:
        args: Git arguments, without the leading "git".
        cwd: Working directory.
        settings: Application settings.

    Returns:
        The running process and its Windows Job Object handle (None elsewhere).

    Raises:
        AppError: CLONE_FAILED with reason ``git_missing`` when git is not installed.
    """
    try:
        process = subprocess.Popen(
            ["git", *GIT_SAFE_CONFIG, *args],
            cwd=cwd,
            env=build_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **git_process_options(),
        )
    except FileNotFoundError as exc:
        raise AppError(
            ErrorCode.CLONE_FAILED, "git is not installed on the server", {"step": args[0], "reason": "git_missing"}
        ) from exc
    return process, create_kill_group(process.pid)


def kill_process_tree(process: subprocess.Popen[bytes], job: int | None, settings: Settings) -> None:
    """Kill a process and every process it started.

    Killing only git would leave helpers such as ``git-remote-https`` running, holding the network, the workspace
    folder and git's output pipe. Windows terminates the Job Object (falling back to ``taskkill /T /F``); other
    systems kill the whole process group.

    Args:
        process: Process started by ``start_git``.
        job: Its Job Object handle, or None.
        settings: Application settings (``git_kill_timeout_s``).
    """
    try:
        if job is not None and windows_kernel32().TerminateJobObject(job, 1):
            pass
        elif os.name == "nt":
            if process.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=settings.git_kill_timeout_s,
                    check=False,
                )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("process_tree_kill_failed", extra={"pid": process.pid, "exc_type": type(exc).__name__})
    if process.poll() is None:
        process.kill()


def collect_git_output(process: subprocess.Popen[bytes], job: int | None, step: str, settings: Settings) -> str:
    """Wait for git to finish, killing its whole process tree if it runs past ``clone_timeout_s``.

    Args:
        process: Process started by ``start_git``.
        job: Its Job Object handle, or None.
        step: Git subcommand, for errors and logs.
        settings: Application settings (timeout and stderr log size).

    Returns:
        Standard output of the command.

    Raises:
        AppError: CLONE_FAILED with ``step`` and ``reason`` (timeout or exit_code) in the details.
    """
    try:
        stdout, stderr = process.communicate(timeout=settings.clone_timeout_s)
    except subprocess.TimeoutExpired as exc:
        kill_process_tree(process, job, settings)
        process.communicate()
        raise AppError(
            ErrorCode.CLONE_FAILED,
            f"git {step} timed out after {settings.clone_timeout_s}s",
            {"step": step, "reason": "timeout"},
        ) from exc
    if process.returncode != 0:
        message = stderr.decode(errors="replace")[-settings.git_stderr_max_chars :].strip()
        logger.warning("git_failed", extra={"step": step, "exit_code": process.returncode, "stderr": message})
        raise AppError(
            ErrorCode.CLONE_FAILED,
            f"git {step} failed",
            {"step": step, "reason": "exit_code", "exit_code": process.returncode},
        )
    return stdout.decode(errors="replace").strip()


async def run_git(args: list[str], cwd: Path, settings: Settings) -> str:
    """Run one git command; if the calling task is cancelled, kill git and everything it started.

    Launching is quick, so it happens on the event loop: a launch inside a thread could finish after a
    cancellation and leak the process. Waiting happens in a thread (decision 8: no asyncio subprocesses).
    ``asyncio.timeout`` or a shutdown cancels only the wait; this function then kills the process tree and waits
    for the waiting thread to end, which is prompt once nothing holds git's pipes. So a cancelled job leaves no
    process behind and the worker can exit at once.

    Args:
        args: Git arguments, without the leading "git".
        cwd: Working directory.
        settings: Application settings.

    Returns:
        Standard output of the command.

    Raises:
        AppError: CLONE_FAILED when git is missing, fails or times out.
    """
    process, job = start_git(args, cwd, settings)
    waiter = asyncio.ensure_future(asyncio.to_thread(collect_git_output, process, job, args[0], settings))
    try:
        return await asyncio.shield(waiter)
    except asyncio.CancelledError:
        await asyncio.shield(asyncio.to_thread(kill_process_tree, process, job, settings))
        await asyncio.shield(asyncio.gather(waiter, return_exceptions=True))
        logger.info("git_cancelled", extra={"step": args[0], "pid": process.pid})
        raise
    finally:
        if waiter.done():
            close_kill_group(job)


def is_within(candidate: str, root: str) -> bool:
    """Tell whether a path is the root itself or lies inside it, comparing absolute, case-normalized paths.

    The check is lexical on purpose: it never follows symlinks, so a link inside the root that points elsewhere
    is judged by where it sits, not by its target (callers must still refuse to chmod links).

    Args:
        candidate: Path to check.
        root: Root folder.

    Returns:
        True for the root and anything under it; False for its parent, siblings and other drives.
    """
    candidate_abs = os.path.normcase(os.path.abspath(candidate))
    root_abs = os.path.normcase(os.path.abspath(root))
    try:
        return os.path.commonpath([candidate_abs, root_abs]) == root_abs
    except ValueError:
        return False


def make_writable(target: str, root: str) -> None:
    """Give the owner write access to one entry of the tree being deleted, and to nothing else.

    Args:
        target: File or folder to change.
        root: Root of the tree being deleted; paths outside it and symlinks (``chmod`` would follow them) are
            left untouched.

    Raises:
        OSError: When the permission change fails.
    """
    if not is_within(target, root) or os.path.islink(target):
        return
    os.chmod(target, stat.S_IRWXU if os.path.isdir(target) else stat.S_IREAD | stat.S_IWRITE)


def retry_writable_handler(root: str, left: list[str]) -> Callable[[Callable[..., object], str, BaseException], None]:
    """Build the ``shutil.rmtree`` error handler that retries a refused delete once after making it writable.

    Windows refuses to delete a file with the read-only flag (git sets it on object files); Linux refuses to delete
    an entry of a folder without write permission. So both the entry and its parent are made writable, but only
    when they lie inside ``root``: the root's own parent and anything outside the tree are never changed. Only
    deletes are retried; a failed ``open``, ``lstat`` or ``scandir`` is recorded as left over.

    Args:
        root: Absolute path of the tree being deleted.
        left: List that receives every path that could not be deleted.

    Returns:
        A function for ``shutil.rmtree(..., onexc=...)``.
    """

    def retry_writable(function: Callable[..., object], failed: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        if function not in DELETE_FUNCTIONS or not is_within(failed, root):
            left.append(failed)
            return
        try:
            make_writable(os.path.dirname(failed), root)
            make_writable(failed, root)
            function(failed)
        except OSError:
            left.append(failed)

    return retry_writable


def remove_tree_blocking(path: Path) -> list[str]:
    """Delete a folder tree, making read-only entries inside it writable when a delete is refused.

    Args:
        path: Folder to delete; a missing folder is fine.

    Returns:
        Paths that could not be deleted (empty when everything is gone).
    """
    left: list[str] = []
    shutil.rmtree(path, onexc=retry_writable_handler(os.path.abspath(path), left))
    return left


async def remove_workspace(path: Path) -> bool:
    """Delete a workspace folder without blocking the event loop.

    Args:
        path: Workspace folder.

    Returns:
        True when the folder is gone; False (and a warning log) when some files could not be deleted.
    """
    left = await asyncio.to_thread(remove_tree_blocking, path)
    if left:
        logger.warning("workspace_remove_incomplete", extra={"workspace": path.name, "files_left": len(left)})
    return not left


async def checkout_commit(clone_url: str, commit_sha: str, workspace: Path, settings: Settings) -> None:
    """Fetch exactly one commit with depth 1 into an empty folder and check it out.

    Args:
        clone_url: Public HTTPS clone URL.
        commit_sha: Pinned commit SHA.
        workspace: Empty folder for the repository.
        settings: Application settings.

    Raises:
        AppError: CLONE_FAILED when git fails or the checked-out commit is not the pinned one.
    """
    await run_git(["init", "--quiet"], workspace, settings)
    await run_git(["remote", "add", "origin", clone_url], workspace, settings)
    await run_git(["fetch", "--quiet", "--depth", "1", "--no-tags", "origin", commit_sha], workspace, settings)
    await run_git(["checkout", "--quiet", "--detach", "FETCH_HEAD"], workspace, settings)
    head_sha = await run_git(["rev-parse", "HEAD"], workspace, settings)
    if head_sha != commit_sha:
        raise AppError(
            ErrorCode.CLONE_FAILED,
            "Downloaded commit does not match the pinned commit",
            {"step": "rev-parse", "reason": "sha_mismatch"},
        )


def is_forbidden_path_text(relative_path: str) -> bool:
    """Reject path text that is absolute or Windows-special before touching the file system.

    Args:
        relative_path: Path as the caller wrote it.

    Returns:
        True for empty paths, NUL bytes, colons (drives and NTFS streams) and absolute or UNC paths.
    """
    windows_path = PureWindowsPath(relative_path)
    return (
        not relative_path.strip()
        or "\x00" in relative_path
        or ":" in relative_path
        or PurePosixPath(relative_path).is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or bool(windows_path.root)
    )


def is_git_dir_name(part: str) -> bool:
    """Match .git in every spelling Windows treats as the same folder.

    Args:
        part: One path component.

    Returns:
        True for .git in any letter case, with trailing dots or spaces, or as its 8.3 short name.
    """
    name = part.rstrip(" .").casefold()
    return name == ".git" or GIT_SHORT_NAME_PATTERN.fullmatch(name) is not None


def resolve_inside_repo(repo_root: Path, relative_path: str) -> Path:
    """Resolve a path the agent asks for and refuse anything outside the repository or inside .git.

    Args:
        repo_root: Root of the checked-out repository.
        relative_path: Path relative to the repository root.

    Returns:
        Absolute, resolved path inside the repository.

    Raises:
        AppError: PATH_NOT_ALLOWED when the path is absolute, escapes the repository (also through a symlink)
            or points into .git.
    """
    error = AppError(ErrorCode.PATH_NOT_ALLOWED, "Path is outside the repository", {"path": relative_path})
    if is_forbidden_path_text(relative_path):
        raise error
    root = repo_root.resolve()
    candidate = (root / relative_path).resolve()
    if not candidate.is_relative_to(root):
        raise error
    if any(is_git_dir_name(part) for part in candidate.relative_to(root).parts):
        raise error
    return candidate
