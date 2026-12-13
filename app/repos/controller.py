import asyncio
import logging
import os
import re
import shutil
import stat
import time
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.core.errors import RETRY_AFTER_DETAIL, AppError, ErrorCode
from app.core.http import jittered_backoff, parse_retry_after
from app.core.process import ProcessResult, capped_text, clean_env, run_process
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
DELETE_FUNCTIONS = (os.unlink, os.remove, os.rmdir)

Sleeper = Callable[[float], Awaitable[None]]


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


async def github_request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    repo: RepoRef,
    settings: Settings,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    sleep: Sleeper = asyncio.sleep,
) -> httpx.Response:
    """Send a GitHub API request, retrying transient failures with exponential backoff, and return the final
    response without judging it (the caller maps non-success statuses).

    Retried: transport errors, 429, 5xx and a 403 with Retry-After (the secondary rate limit). The hourly (primary)
    rate limit and a Retry-After longer than ``http_backoff_max_s`` fail at once. Only send a write here when
    repeating it is safe (content-addressed objects, or a create whose "already exists" answer the caller handles).

    Args:
        client: GitHub API client.
        method: HTTP method.
        path: API path, for example /repos/owner/name.
        repo: Repository being requested, used for errors and logs.
        settings: Application settings (``http_max_retries``, ``http_backoff_*``).
        headers: Extra request headers.
        params: Query parameters.
        json_body: JSON request body.
        sleep: Sleep function (a fake clock in tests).

    Returns:
        The last response: a success, or a failure that is not transient or used up the retries.

    Raises:
        AppError: UPSTREAM_FAILED when GitHub cannot be reached; GITHUB_RATE_LIMITED for the primary limit or a long
            Retry-After.
    """
    response: httpx.Response | None = None
    for attempt in range(settings.http_max_retries + 1):
        is_last = attempt == settings.http_max_retries
        try:
            response = await client.request(method, path, headers=headers, params=params, json=json_body)
        except httpx.TransportError as exc:
            logger.warning(
                "github_transport_error",
                extra={"repo": repo.full_name, "attempt": attempt, "error": type(exc).__name__},
            )
            if is_last:
                raise AppError(ErrorCode.UPSTREAM_FAILED, "Could not reach GitHub", {"reason": "transport"}) from exc
            await sleep(backoff_delay(attempt, settings))
            continue
        if response.is_success or is_last or not should_retry(response):
            if is_primary_rate_limit(response):
                raise rate_limited_error(response, repo, time.time())
            return response
        retry_after = parse_retry_after(response)
        if retry_after is not None and retry_after > settings.http_backoff_max_s:
            raise rate_limited_error(response, repo, time.time())
        logger.warning(
            "github_retry",
            extra={"repo": repo.full_name, "attempt": attempt, "upstream_status": response.status_code},
        )
        await sleep(retry_after if retry_after is not None else backoff_delay(attempt, settings))
    if response is None:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub API request failed")
    return response


async def github_get(
    client: httpx.AsyncClient,
    path: str,
    repo: RepoRef,
    settings: Settings,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """GET a GitHub API path, retrying transient failures with exponential backoff (``github_request``).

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
    response = await github_request(client, "GET", path, repo, settings, headers=headers, params=params)
    raise_for_github_error(response, repo)
    return response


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
        Environment mapping for the git process.
    """
    return clean_env(GIT_ENV)


def git_failure(step: str, result: ProcessResult, settings: Settings) -> AppError:
    """Turn a failed git command into the error the client sees; stderr is logged, never returned.

    Args:
        step: Git subcommand.
        result: Finished process.
        settings: Application settings (``git_stderr_max_chars``).

    Returns:
        CLONE_FAILED with ``step`` and ``reason`` (timeout or exit_code) in the details.
    """
    if result.timed_out:
        return AppError(
            ErrorCode.CLONE_FAILED,
            f"git {step} timed out after {settings.clone_timeout_s}s",
            {"step": step, "reason": "timeout"},
        )
    message = capped_text(result.stderr)[-settings.git_stderr_max_chars :].strip()
    logger.warning("git_failed", extra={"step": step, "exit_code": result.exit_code, "stderr": message})
    return AppError(
        ErrorCode.CLONE_FAILED,
        f"git {step} failed",
        {"step": step, "reason": "exit_code", "exit_code": result.exit_code},
    )


async def run_git(args: list[str], cwd: Path, settings: Settings) -> str:
    """Run one git command without a shell or prompts; if the calling task is cancelled, kill git and every helper.

    ``asyncio.timeout`` or a shutdown cancels only the wait; ``run_process`` then kills the process tree and waits
    for the waiting thread, so a cancelled job leaves no process behind (decision 55).

    Args:
        args: Git arguments, without the leading "git".
        cwd: Working directory.
        settings: Application settings.

    Returns:
        Standard output of the command.

    Raises:
        AppError: CLONE_FAILED when git is missing, fails or times out.
    """
    try:
        result = await run_process(
            ["git", *GIT_SAFE_CONFIG, *args],
            cwd=cwd,
            env=build_git_env(),
            timeout_s=settings.clone_timeout_s,
            head_bytes=settings.git_output_max_bytes,
            tail_bytes=settings.git_stderr_max_chars * 4,
            kill_timeout_s=settings.git_kill_timeout_s,
        )
    except FileNotFoundError as exc:
        raise AppError(
            ErrorCode.CLONE_FAILED, "git is not installed on the server", {"step": args[0], "reason": "git_missing"}
        ) from exc
    if result.timed_out or result.exit_code != 0:
        raise git_failure(args[0], result, settings)
    return capped_text(result.stdout).strip()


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


def normalize_repo_path(path: str) -> str | None:
    """Turn a repository path written by the LLM into one POSIX relative path, the same on every OS.

    Backslashes become ``/`` and ``.`` segments are dropped. Absolute paths, drive letters and other colons, NUL
    bytes, and empty or ``..`` segments are refused. ``resolve_inside_repo`` stays the final guard on the file system.

    Args:
        path: Path as the model wrote it.

    Returns:
        The normalized path (``pkg/mod.py``), or None when it is not a plain path inside the repository.
    """
    text = path.replace("\\", "/")
    if not text.strip() or "\x00" in text or ":" in text or text.startswith("/"):
        return None
    parts = [part for part in text.split("/") if part != "."]
    if not parts or any(not part or part == ".." for part in parts):
        return None
    return "/".join(parts)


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
