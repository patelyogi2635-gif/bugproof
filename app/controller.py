import asyncio
import logging
import os
import re
import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import httpx
from fastapi import HTTPException, status

from app.core.config import Settings
from app.model import RepoInspection, RepoMetadata, RepoRef, RepoSnapshot, TreeStats

logger = logging.getLogger(__name__)

GITHUB_URL_PATTERN = re.compile(
    r"^https://github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<name>[A-Za-z0-9._-]{1,100}?)"
    r"(?:\.git)?"
    r"(?:/tree/(?P<ref>[A-Za-z0-9._/-]{1,200}))?"
    r"/?$"
)
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
DEPENDENCY_FILES = {"requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "poetry.lock", "uv.lock"}
UNPROCESSABLE = 422
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_LFS_SKIP_SMUDGE": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GCM_INTERACTIVE": "never",
}


def parse_repo_url(repo_url: str, ref: str | None = None) -> RepoRef:
    """Parse and validate a public GitHub repository URL.

    Args:
        repo_url: URL such as https://github.com/owner/repo or https://github.com/owner/repo/tree/branch.
        ref: Optional branch, tag or SHA that overrides any ref found in the URL.

    Returns:
        RepoRef with owner, repository name and optional ref.

    Raises:
        HTTPException: 422 when the URL is not a valid github.com repository URL.
    """
    match = GITHUB_URL_PATTERN.match(repo_url.strip())
    if match is None or match["name"] in {".", ".."}:
        raise HTTPException(UNPROCESSABLE, "Expected a URL like https://github.com/<owner>/<repo>")
    chosen_ref = ref or match["ref"]
    if chosen_ref is not None and (".." in chosen_ref or chosen_ref.startswith(("-", "/"))):
        raise HTTPException(UNPROCESSABLE, "Invalid branch, tag or commit reference")
    return RepoRef(owner=match["owner"], name=match["name"], ref=chosen_ref)


def build_github_client(settings: Settings) -> httpx.AsyncClient:
    """Create the shared GitHub API client, opened once at application startup.

    Args:
        settings: Application settings.

    Returns:
        Configured httpx.AsyncClient.
    """
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "bugproof"}
    if settings.github_token is not None:
        headers["Authorization"] = f"Bearer {settings.github_token.get_secret_value()}"
    return httpx.AsyncClient(
        base_url=settings.github_api_url,
        headers=headers,
        timeout=httpx.Timeout(settings.http_timeout_s),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
    )


def raise_for_github_error(response: httpx.Response, repo: RepoRef) -> None:
    """Translate GitHub API errors into API errors for our callers.

    Args:
        response: Response from the GitHub API.
        repo: Repository being requested.

    Raises:
        HTTPException: 404 for missing or private repositories, 429 when the GitHub rate limit is exhausted,
            502 for any other upstream failure.
    """
    if response.is_success:
        return
    if response.status_code in {404, 422}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Repository or ref not found or not public: {repo.full_name}")
    if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0":
        reset_at = response.headers.get("x-ratelimit-reset", "unknown")
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"GitHub rate limit reached, resets at epoch {reset_at}")
    logger.warning("github_api_error repo=%s status=%s", repo.full_name, response.status_code)
    raise HTTPException(status.HTTP_502_BAD_GATEWAY, "GitHub API request failed")


async def github_get(
    client: httpx.AsyncClient,
    path: str,
    repo: RepoRef,
    settings: Settings,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """GET a GitHub API path with retries and exponential backoff for transient failures.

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
        HTTPException: When the request fails after all retries or GitHub returns a non-retryable error.
    """
    for attempt in range(settings.http_max_retries + 1):
        try:
            response = await client.get(path, headers=headers, params=params)
        except httpx.TransportError as exc:
            logger.warning(
                "github_transport_error repo=%s attempt=%s error=%s", repo.full_name, attempt, type(exc).__name__
            )
            if attempt == settings.http_max_retries:
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not reach GitHub") from exc
        else:
            is_rate_limited = response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0"
            if response.status_code not in RETRYABLE_STATUS or is_rate_limited or attempt == settings.http_max_retries:
                raise_for_github_error(response, repo)
                return response
        await asyncio.sleep(min(2**attempt * 0.5, 8.0))
    raise HTTPException(status.HTTP_502_BAD_GATEWAY, "GitHub API request failed")


async def fetch_repo_metadata(client: httpx.AsyncClient, repo: RepoRef, settings: Settings) -> RepoMetadata:
    """Fetch repository metadata from the GitHub REST API.

    Args:
        client: Shared GitHub API client.
        repo: Parsed repository reference.
        settings: Application settings.

    Returns:
        RepoMetadata for the repository.

    Raises:
        HTTPException: When the repository is missing, private or GitHub fails.
    """
    response = await github_get(client, f"/repos/{repo.owner}/{repo.name}", repo, settings)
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
        HTTPException: When the ref does not exist or GitHub returns an unexpected value.
    """
    response = await github_get(
        client,
        f"/repos/{repo.owner}/{repo.name}/commits/{ref}",
        repo,
        settings,
        headers={"Accept": "application/vnd.github.sha"},
    )
    sha = response.text.strip()
    if not SHA_PATTERN.match(sha):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "GitHub returned an invalid commit SHA")
    return sha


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
    test_files = [
        path
        for path in python_paths
        if "tests" in path.parts or "test" in path.parts or path.name.startswith("test_") or path.stem.endswith("_test")
    ]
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
        HTTPException: When GitHub fails.
    """
    response = await github_get(
        client,
        f"/repos/{repo.owner}/{repo.name}/git/trees/{commit_sha}",
        repo,
        settings,
        params={"recursive": "1"},
    )
    data = response.json()
    return summarize_tree(data.get("tree", []), bool(data.get("truncated", False)))


def enforce_limits(metadata: RepoMetadata, stats: TreeStats, settings: Settings) -> None:
    """Reject repositories that v1 does not support before anything is downloaded.

    Args:
        metadata: Repository metadata.
        stats: File statistics at the pinned commit.
        settings: Application settings.

    Raises:
        HTTPException: 422 listing every limit the repository breaks.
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
    if problems:
        raise HTTPException(UNPROCESSABLE, "; ".join(problems))


async def inspect_repo(client: httpx.AsyncClient, repo_url: str, ref: str | None, settings: Settings) -> RepoInspection:
    """Validate a repository URL and inspect it through the GitHub API without cloning.

    Args:
        client: Shared GitHub API client.
        repo_url: GitHub repository URL from the user.
        ref: Optional branch, tag or commit SHA.
        settings: Application settings.

    Returns:
        RepoInspection with metadata, the pinned commit SHA and file statistics.

    Raises:
        HTTPException: When the URL is invalid, the repository is unavailable or it breaks a limit.
    """
    repo = parse_repo_url(repo_url, ref)
    metadata = await fetch_repo_metadata(client, repo, settings)
    chosen_ref = repo.ref or metadata.default_branch
    commit_sha = await resolve_commit_sha(client, repo, chosen_ref, settings)
    stats = await fetch_tree_stats(client, repo, commit_sha, settings)
    enforce_limits(metadata, stats, settings)
    logger.info(
        "repo_inspected repo=%s ref=%s sha=%s files=%s",
        metadata.full_name,
        chosen_ref,
        commit_sha[:12],
        stats.total_files,
    )
    return RepoInspection(metadata=metadata, ref=chosen_ref, commit_sha=commit_sha, stats=stats)


def run_git_blocking(args: list[str], cwd: Path, timeout_s: float) -> str:
    """Run one git command without a shell, with a timeout and no interactive prompts.

    Args:
        args: Git arguments, without the leading "git".
        cwd: Working directory.
        timeout_s: Seconds before the process is killed.

    Returns:
        Standard output of the command.

    Raises:
        RuntimeError: When git is missing, exits with an error or exceeds the timeout.
    """
    command = ["git", "-c", "core.symlinks=false", "-c", "protocol.file.allow=never", *args]
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env={**os.environ, **GIT_ENV},
            capture_output=True,
            timeout=timeout_s,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("git is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {args[0]} timed out after {timeout_s}s") from exc
    if completed.returncode != 0:
        stderr = completed.stderr.decode(errors="replace")[-500:].strip()
        raise RuntimeError(f"git {args[0]} failed (exit {completed.returncode}): {stderr or 'no error output'}")
    return completed.stdout.decode(errors="replace").strip()


async def run_git(args: list[str], cwd: Path, timeout_s: float) -> str:
    """Run git in a worker thread so it works on every OS and asyncio event loop.

    Args:
        args: Git arguments, without the leading "git".
        cwd: Working directory.
        timeout_s: Seconds before the process is killed.

    Returns:
        Standard output of the command.

    Raises:
        RuntimeError: When git is missing, exits with an error or exceeds the timeout.
    """
    return await asyncio.to_thread(run_git_blocking, args, cwd, timeout_s)


async def remove_workspace(path: Path) -> None:
    """Delete a run workspace without blocking the event loop.

    Args:
        path: Workspace directory.
    """
    await asyncio.to_thread(shutil.rmtree, path, True)


async def clone_repo(inspection: RepoInspection, settings: Settings, run_id: str | None = None) -> RepoSnapshot:
    """Download exactly the inspected commit with a depth-1 fetch into a fresh workspace.

    Args:
        inspection: Result of inspect_repo.
        settings: Application settings.
        run_id: Optional run identifier used as the workspace folder name.

    Returns:
        RepoSnapshot with the local path of the checked-out code.

    Raises:
        RuntimeError: When git fails, times out or the checked-out commit does not match the pinned SHA.
    """
    workspace = settings.workspace_root / (run_id or uuid.uuid4().hex) / "repo"
    await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
    timeout_s = settings.clone_timeout_s
    try:
        await run_git(["init", "--quiet"], workspace, timeout_s)
        await run_git(["remote", "add", "origin", inspection.metadata.clone_url], workspace, timeout_s)
        await run_git(
            ["fetch", "--quiet", "--depth", "1", "--no-tags", "origin", inspection.commit_sha], workspace, timeout_s
        )
        await run_git(["checkout", "--quiet", "--detach", "FETCH_HEAD"], workspace, timeout_s)
        head_sha = await run_git(["rev-parse", "HEAD"], workspace, timeout_s)
        if head_sha != inspection.commit_sha:
            raise RuntimeError(f"Checked out {head_sha}, expected {inspection.commit_sha}")
    except (RuntimeError, OSError):
        await remove_workspace(workspace.parent)
        raise
    logger.info("repo_cloned repo=%s sha=%s path=%s", inspection.metadata.full_name, head_sha[:12], workspace)
    return RepoSnapshot(inspection=inspection, local_path=str(workspace), fetched_at=datetime.now(UTC))


def resolve_inside_repo(repo_root: Path, relative_path: str) -> Path:
    """Resolve a path the agent asks for and refuse anything that escapes the repository.

    Args:
        repo_root: Root of the checked-out repository.
        relative_path: Path relative to the repository root.

    Returns:
        Absolute, resolved path inside the repository.

    Raises:
        PermissionError: When the path points outside the repository or into .git.
    """
    root = repo_root.resolve()
    candidate = (root / relative_path).resolve()
    if not candidate.is_relative_to(root) or ".git" in candidate.relative_to(root).parts:
        raise PermissionError(f"Path is outside the repository: {relative_path}")
    return candidate
