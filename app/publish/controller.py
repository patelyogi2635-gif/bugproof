import ast
import asyncio
import base64
import binascii
import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import httpx
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.controller import PROVEN, fix_order
from app.agent.fixes import apply_edit, unified_diff
from app.agent.model import CodeEdit, FixStatus, HypothesisRecord
from app.agent.repository import load_agent_progress
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.publish.model import (
    BaseTree,
    CommitIdentity,
    FixToPublish,
    PlannedFile,
    PublicationOut,
    PublicationRecord,
    PublishPlan,
    PublishResult,
    PullRequestRef,
    RepoAccess,
    TreeEntry,
    WritePacer,
)
from app.publish.repository import count_fixed, get_publication, lock_run, queue_publication
from app.report.controller import ZERO_WIDTH_SPACE, flat_text, get_run_report, render_report_markdown
from app.repos.controller import Sleeper, github_request, is_valid_ref, repo_api_path
from app.repos.model import RepoRef
from app.runs.controller import to_run_out
from app.runs.model import APPROVABLE_STATUSES, EventType, RunOut, RunRecord, RunStatus
from app.runs.repository import append_event, get_run, transition_status

logger = logging.getLogger(__name__)

APPROVAL_HEADER = "X-BugProof-Approval-Token"
BRANCH_PREFIX = "bugproof/"
REPRO_DIR = "tests/bugproof"
REPRO_NAME = "test_bugproof_{seq}.py"
BLOB_MODE = "100644"
EDITABLE_MODES = frozenset({"100644", "100755"})
COMMIT_AUTHOR_NAME = "BugProof"
NOREPLY_EMAIL = "{user_id}+{login}@users.noreply.github.com"
PR_BODY_LIMIT = 65_536
PR_CUT_NOTE = "\n\n_The body was cut to fit GitHub's limit._\n"
COMMIT_LINE_CHARS = 120
SHORT_SHA = 12
PULLS_PAGE = "10"
NOT_ENABLED_MESSAGE = "Publishing is disabled on this server"
BAD_TOKEN_MESSAGE = "Missing or wrong approval token"

Clock = Callable[[], float]
Saver = Callable[[dict[str, Any]], Awaitable[None]]


def publish_branch(run_id: UUID) -> str:
    """Name the branch a run publishes to.

    Args:
        run_id: Run ID.

    Returns:
        ``bugproof/<run-id>``.
    """
    return f"{BRANCH_PREFIX}{run_id}"


def is_repo_allowed(full_name: str, settings: Settings) -> bool:
    """Tell whether a repository is on the publish allowlist (letter case ignored, as GitHub does).

    Args:
        full_name: ``owner/name``.
        settings: Application settings (``publish_allowed_repos``).

    Returns:
        True when the repository is listed.
    """
    return full_name.lower() in {name.lower() for name in settings.publish_allowed_repos}


def ensure_publish_allowed(full_name: str, settings: Settings) -> None:
    """Refuse to publish when publishing is off or the repository is not allowlisted.

    Args:
        full_name: ``owner/name`` of the target repository.
        settings: Application settings.

    Raises:
        AppError: PUBLISH_DISABLED or REPO_NOT_ALLOWED (403).
    """
    if not settings.publish_enabled:
        raise AppError(ErrorCode.PUBLISH_DISABLED, NOT_ENABLED_MESSAGE)
    if not is_repo_allowed(full_name, settings):
        raise AppError(
            ErrorCode.REPO_NOT_ALLOWED,
            "This repository is not on the publish allowlist",
            {"repo": full_name},
        )


def check_approval_token(provided: str | None, settings: Settings) -> None:
    """Check the approval header in constant time. The token is never logged or echoed.

    Args:
        provided: Value of the ``X-BugProof-Approval-Token`` header, if sent.
        settings: Application settings (``publish_enabled``, ``publish_approval_token``).

    Raises:
        AppError: PUBLISH_DISABLED (403) when publishing is off, since there is then no token to compare with;
            UNAUTHORIZED (401) when the header is missing or wrong.
    """
    expected = settings.publish_approval_token
    if not settings.publish_enabled or expected is None:
        raise AppError(ErrorCode.PUBLISH_DISABLED, NOT_ENABLED_MESSAGE)
    if provided is None or not hmac.compare_digest(
        provided.encode("utf-8"), expected.get_secret_value().encode("utf-8")
    ):
        raise AppError(ErrorCode.UNAUTHORIZED, BAD_TOKEN_MESSAGE, {"header": APPROVAL_HEADER})


def completion_status(fixed: int, full_name: str, settings: Settings) -> RunStatus:
    """Choose how a finished analysis ends: waiting for approval only when there is something it could publish.

    Args:
        fixed: Number of accepted fixes.
        full_name: ``owner/name`` of the run's repository.
        settings: Worker settings.

    Returns:
        ``awaiting_approval`` with at least one fix, publishing enabled and the repository allowlisted; else ``done``.
    """
    if fixed > 0 and settings.publish_enabled and is_repo_allowed(full_name, settings):
        return RunStatus.AWAITING_APPROVAL
    return RunStatus.DONE


def to_publication_out(publication: PublicationRecord, run_status: RunStatus) -> PublicationOut:
    """Convert a stored publication into the API shape, without lease columns.

    Args:
        publication: Stored publication.
        run_status: The run's current status.

    Returns:
        PublicationOut.
    """
    return PublicationOut(
        run_status=run_status, **publication.model_dump(exclude={"lease_token", "lease_owner", "lease_expires_at"})
    )


async def approve_run(
    engine: AsyncEngine, run_id: UUID, approval_token: str | None, settings: Settings
) -> tuple[PublicationOut, bool]:
    """Approve a run's fixes and queue its publish job; approving again returns the existing job (idempotent).

    The run row is locked first, so of many concurrent approvals one queues the job and the others see it.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        approval_token: Value of the approval header.
        settings: Application settings.

    Returns:
        The publication, and True when this call queued it (False when it was already publishing or published).

    Raises:
        AppError: PUBLISH_DISABLED, UNAUTHORIZED, RUN_NOT_FOUND, REPO_NOT_ALLOWED, INVALID_RUN_TRANSITION (the run is
            not waiting for approval), NOTHING_TO_PUBLISH.
    """
    check_approval_token(approval_token, settings)
    async with transaction(engine, settings) as conn:
        run = await lock_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        ensure_publish_allowed(run.repo_full_name, settings)
        if run.status in {RunStatus.PUBLISHING, RunStatus.PUBLISHED}:
            existing = await get_publication(conn, run_id)
            if existing is not None:
                return to_publication_out(existing, run.status), False
        if run.status not in APPROVABLE_STATUSES:
            raise AppError(
                ErrorCode.INVALID_RUN_TRANSITION,
                f"Only a run waiting for approval can be approved; this one is {run.status.value}",
                {"run_id": str(run_id), "from": run.status.value, "to": RunStatus.PUBLISHING.value},
            )
        if await count_fixed(conn, run_id) == 0:
            raise AppError(ErrorCode.NOTHING_TO_PUBLISH, "The run has no accepted fix", {"run_id": str(run_id)})
        record = await transition_status(conn, run_id, RunStatus.PUBLISHING, APPROVABLE_STATUSES)
        if record is None:
            raise AppError(ErrorCode.INVALID_RUN_TRANSITION, "The run changed state", {"run_id": str(run_id)})
        publication = await queue_publication(conn, run_id, run.repo_full_name, publish_branch(run_id))
        await append_event(
            conn, run_id, EventType.STATUS_CHANGED, {"status": RunStatus.PUBLISHING.value, "approved": True}
        )
    logger.info("run_approved", extra={"run_id": str(run_id), "repo": run.repo_full_name})
    return to_publication_out(publication, record.status), True


async def reject_run(
    engine: AsyncEngine, run_id: UUID, approval_token: str | None, reason: str | None, settings: Settings
) -> RunOut:
    """Reject a run's fixes: nothing is published and the run ends ``rejected``.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        approval_token: Value of the approval header.
        reason: Optional reason, stored (flattened and capped) in the ``status_changed`` event.
        settings: Application settings.

    Returns:
        The rejected run.

    Raises:
        AppError: PUBLISH_DISABLED, UNAUTHORIZED, RUN_NOT_FOUND, INVALID_RUN_TRANSITION.
    """
    check_approval_token(approval_token, settings)
    async with transaction(engine, settings) as conn:
        run = await lock_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        record = await transition_status(conn, run_id, RunStatus.REJECTED, APPROVABLE_STATUSES)
        if record is None:
            raise AppError(
                ErrorCode.INVALID_RUN_TRANSITION,
                f"Only a run waiting for approval can be rejected; this one is {run.status.value}",
                {"run_id": str(run_id), "from": run.status.value, "to": RunStatus.REJECTED.value},
            )
        data: dict[str, Any] = {"status": RunStatus.REJECTED.value}
        if reason and reason.strip():
            data["reason"] = flat_text(reason, settings.publish_reject_reason_max_chars)
        await append_event(conn, run_id, EventType.STATUS_CHANGED, data)
    logger.info("run_rejected", extra={"run_id": str(run_id)})
    return to_run_out(record)


async def get_run_publication(engine: AsyncEngine, run_id: UUID, settings: Settings) -> PublicationOut:
    """Get a run's publish job.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        settings: Application settings.

    Returns:
        The publication.

    Raises:
        AppError: RUN_NOT_FOUND; PUBLICATION_NOT_FOUND before the first approval.
    """
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        publication = await get_publication(conn, run_id)
    if publication is None:
        raise AppError(
            ErrorCode.PUBLICATION_NOT_FOUND, "The run was not approved for publishing", {"run_id": str(run_id)}
        )
    return to_publication_out(publication, run.status)


def build_publish_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient | None:
    """Create the worker's GitHub client for writes, authenticated with the publish token.

    The token only travels in this client's ``Authorization`` header: never in a URL, a process argument, a file
    or a log. Redirects are not followed, so a renamed repository fails instead of being written to elsewhere.

    Args:
        settings: Worker settings.
        transport: Optional transport; tests pass an httpx.MockTransport.

    Returns:
        The client, or None when no publish token is configured.
    """
    if settings.publish_github_token is None:
        return None
    return httpx.AsyncClient(
        base_url=settings.github_api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"bugproof/{settings.app_version}",
            "Authorization": f"Bearer {settings.publish_github_token.get_secret_value()}",
        },
        timeout=httpx.Timeout(settings.http_timeout_s),
        follow_redirects=False,
        transport=transport,
    )


def repo_ref(full_name: str) -> RepoRef:
    """Split ``owner/name`` into a repository reference.

    Args:
        full_name: ``owner/name``.

    Returns:
        RepoRef.
    """
    owner, _, name = full_name.partition("/")
    return RepoRef(owner=owner, name=name)


def upstream_message(response: httpx.Response, settings: Settings) -> str:
    """Read GitHub's error message, flattened, capped and with our own tokens removed.

    Args:
        response: Failed response.
        settings: Application settings.

    Returns:
        The message, or an empty string when there is none.
    """
    try:
        data = response.json()
    except ValueError:
        return ""
    message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(message, str):
        return ""
    text = flat_text(message, settings.publish_upstream_message_max_chars)
    for secret in (settings.publish_github_token, settings.github_token, settings.publish_approval_token):
        if secret is not None and secret.get_secret_value():
            text = text.replace(secret.get_secret_value(), "[redacted]")
    return text


def publish_error(response: httpx.Response, repo: RepoRef, step: str, settings: Settings) -> AppError:
    """Map a failed GitHub write-side response to an AppError.

    Args:
        response: Failed response.
        repo: Target repository.
        step: Publish step, for details and logs.
        settings: Application settings.

    Returns:
        PUBLISH_NO_ACCESS for 401, 403 and 404 (GitHub answers 404 when a token cannot see a repository),
        PUBLISH_CONFLICT for 409 and 422, GITHUB_RATE_LIMITED for a 429, UPSTREAM_FAILED otherwise.
    """
    details = {
        "repo": repo.full_name,
        "step": step,
        "upstream_status": response.status_code,
        "upstream_message": upstream_message(response, settings),
    }
    logger.warning(
        "publish_github_error", extra={"repo": repo.full_name, "step": step, "upstream_status": response.status_code}
    )
    reason = f": {details['upstream_message']}" if details["upstream_message"] else ""
    if response.status_code in {401, 403, 404}:
        return AppError(
            ErrorCode.PUBLISH_NO_ACCESS, f"The publish token cannot write to this repository{reason}", details
        )
    if response.status_code in {409, 422}:
        return AppError(ErrorCode.PUBLISH_CONFLICT, f"GitHub refused the change{reason}", details)
    if response.status_code == 429:
        return AppError(ErrorCode.GITHUB_RATE_LIMITED, "GitHub rate limit reached, try again later", details)
    return AppError(ErrorCode.UPSTREAM_FAILED, "GitHub API request failed", details)


def read_json(response: httpx.Response, step: str) -> Any:
    """Decode a successful GitHub response body.

    Args:
        response: Successful response.
        step: Publish step, for the error.

    Returns:
        The decoded JSON.

    Raises:
        AppError: UPSTREAM_FAILED when the body is not JSON.
    """
    try:
        return response.json()
    except ValueError as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned invalid JSON", {"step": step}) from exc


async def pace_write(pacer: WritePacer, settings: Settings, clock: Clock, sleep: Sleeper) -> None:
    """Keep at least ``publish_write_interval_s`` between content-creating requests (GitHub's secondary limits).

    Args:
        pacer: Time of the last write in this job.
        settings: Application settings.
        clock: Monotonic clock.
        sleep: Sleep function.
    """
    if pacer.last_write_at is not None:
        wait = pacer.last_write_at + settings.publish_write_interval_s - clock()
        if wait > 0:
            await sleep(wait)
    pacer.last_write_at = clock()


async def github_write(
    client: httpx.AsyncClient,
    path: str,
    repo: RepoRef,
    body: dict[str, Any],
    settings: Settings,
    pacer: WritePacer,
    clock: Clock,
    sleep: Sleeper,
) -> httpx.Response:
    """POST a content-creating request, paced, with the shared retry rules.

    Args:
        client: Publish client.
        path: API path.
        repo: Target repository.
        body: JSON body.
        settings: Application settings.
        pacer: Write pacing state.
        clock: Monotonic clock.
        sleep: Sleep function.

    Returns:
        The final response (the caller maps failures).
    """
    await pace_write(pacer, settings, clock, sleep)
    return await github_request(client, "POST", path, repo, settings, json_body=body, sleep=sleep)


async def github_read(
    client: httpx.AsyncClient,
    path: str,
    repo: RepoRef,
    step: str,
    settings: Settings,
    sleep: Sleeper,
    params: dict[str, str] | None = None,
) -> Any:
    """GET a path with the publish client and decode it, mapping failures with ``publish_error``.

    Args:
        client: Publish client.
        path: API path.
        repo: Target repository.
        step: Publish step.
        settings: Application settings.
        sleep: Sleep function.
        params: Query parameters.

    Returns:
        The decoded JSON.

    Raises:
        AppError: From ``publish_error`` or ``read_json``.
    """
    response = await github_request(client, "GET", path, repo, settings, params=params, sleep=sleep)
    if not response.is_success:
        raise publish_error(response, repo, step, settings)
    return read_json(response, step)


def parse_repo_access(data: Any) -> RepoAccess:
    """Read what the publish token may do on a repository from ``GET /repos/{owner}/{name}``.

    Args:
        data: Decoded response.

    Returns:
        RepoAccess; ``can_push`` is False when ``permissions`` is missing.

    Raises:
        AppError: UPSTREAM_FAILED for an unexpected shape.
    """
    try:
        permissions = data.get("permissions") or {}
        return RepoAccess(
            full_name=data["full_name"],
            default_branch=data["default_branch"],
            can_push=permissions.get("push") is True,
            archived=data.get("archived") is True,
        )
    except (AttributeError, KeyError, TypeError, ValidationError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned unexpected repository data") from exc


def check_repo_access(access: RepoAccess, full_name: str, branch: str) -> None:
    """Refuse to write unless the token can push to the exact repository and the branch is safe.

    Args:
        access: What the token may do.
        full_name: Repository the run analyzed.
        branch: Branch to create.

    Raises:
        AppError: PUBLISH_NO_ACCESS without push rights or for an archived repository; PUBLISH_CONFLICT when GitHub
            reports another repository name or the branch would be the default branch or is not a safe ref.
    """
    if access.full_name.lower() != full_name.lower():
        raise AppError(
            ErrorCode.PUBLISH_CONFLICT,
            "GitHub reports a different repository name",
            {"repo": full_name, "github_name": access.full_name},
        )
    if access.archived:
        raise AppError(ErrorCode.PUBLISH_NO_ACCESS, "The repository is archived", {"repo": full_name})
    if not access.can_push:
        raise AppError(
            ErrorCode.PUBLISH_NO_ACCESS, "The publish token has no push access to this repository", {"repo": full_name}
        )
    if not branch.startswith(BRANCH_PREFIX) or not is_valid_ref(branch) or branch == access.default_branch:
        raise AppError(ErrorCode.PUBLISH_CONFLICT, "Refusing to publish to this branch", {"branch": branch})


def parse_identity(data: Any) -> CommitIdentity:
    """Build the commit author from ``GET /user``: the token's owner, through their GitHub noreply address.

    Args:
        data: Decoded response.

    Returns:
        Name ``BugProof`` with ``<id>+<login>@users.noreply.github.com``.

    Raises:
        AppError: UPSTREAM_FAILED for an unexpected shape.
    """
    try:
        login = data["login"]
        user_id = data["id"]
    except (KeyError, TypeError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned unexpected user data") from exc
    if not isinstance(login, str) or not isinstance(user_id, int) or not login:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned unexpected user data")
    return CommitIdentity(name=COMMIT_AUTHOR_NAME, email=NOREPLY_EMAIL.format(user_id=user_id, login=login))


def parse_base_tree(data: Any) -> BaseTree:
    """Read the recursive tree of the pinned commit.

    Args:
        data: Decoded ``GET git/trees/{sha}?recursive=1``.

    Returns:
        The root tree SHA and every entry by path.

    Raises:
        AppError: REPO_LIMIT_EXCEEDED when GitHub truncated the listing; UPSTREAM_FAILED for an unexpected shape.
    """
    try:
        if data.get("truncated"):
            raise AppError(ErrorCode.REPO_LIMIT_EXCEEDED, "The repository tree is too large to publish to")
        entries = [TreeEntry.model_validate(item) for item in data["tree"]]
        return BaseTree(sha=data["sha"], entries={entry.path: entry for entry in entries})
    except (AttributeError, KeyError, TypeError, ValidationError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an unexpected file tree") from exc


def decode_blob(data: Any, path: str, settings: Settings) -> str:
    """Decode a ``GET git/blobs/{sha}`` answer as exact UTF-8 text, newlines kept.

    Args:
        data: Decoded response.
        path: Repository path, for errors.
        settings: Application settings (``publish_max_file_bytes``).

    Returns:
        The text.

    Raises:
        AppError: PUBLISH_CONFLICT when the file is too large, binary or not UTF-8; UPSTREAM_FAILED for an
            unexpected shape.
    """
    try:
        if data.get("encoding") != "base64":
            raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned a blob in an unexpected encoding")
        raw = base64.b64decode(data["content"], validate=False)
    except (AttributeError, KeyError, TypeError, binascii.Error, ValueError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an unexpected blob") from exc
    if len(raw) > settings.publish_max_file_bytes:
        raise AppError(ErrorCode.PUBLISH_CONFLICT, "A file to change is too large", {"path": path})
    if b"\x00" in raw:
        raise AppError(ErrorCode.PUBLISH_CONFLICT, "A file to change is binary", {"path": path})
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AppError(ErrorCode.PUBLISH_CONFLICT, "A file to change is not UTF-8", {"path": path}) from exc


def is_plain_path(path: str) -> bool:
    """Tell whether a path is a plain relative POSIX path inside the repository.

    Args:
        path: Candidate path.

    Returns:
        True when it has no backslash, no absolute start, no empty, ``.`` or ``..`` part.
    """
    if not path or "\\" in path or path.startswith("/") or "\x00" in path:
        return False
    return all(part not in {"", ".", ".."} for part in path.split("/"))


def repro_path(seq: int) -> str:
    """Path of a fix's repro test in the published branch.

    Args:
        seq: Finding ``seq``.

    Returns:
        ``tests/bugproof/test_bugproof_<seq>.py``.
    """
    return f"{REPRO_DIR}/{REPRO_NAME.format(seq=seq)}"


def check_paths(fixes: list[FixToPublish], tree: BaseTree) -> list[str]:
    """Check every path a publish touches against the pinned commit's tree.

    Args:
        fixes: Fixes to publish.
        tree: Pinned commit's tree.

    Returns:
        The source paths to read, in first-use order.

    Raises:
        AppError: PUBLISH_CONFLICT when an edited file is not a plain ``.py`` path of a regular file in the tree or
            sits under ``tests/bugproof/``, or a repro test path already exists.
    """
    sources: list[str] = []
    for fix in fixes:
        for edit in fix.edits:
            path = edit.get("file", "")
            entry = tree.entries.get(path)
            if (
                not is_plain_path(path)
                or PurePosixPath(path).suffix != ".py"
                or path.startswith(REPRO_DIR + "/")
                or entry is None
                or entry.type != "blob"
                or entry.mode not in EDITABLE_MODES
            ):
                raise AppError(
                    ErrorCode.PUBLISH_CONFLICT,
                    "A fix edits a path that is not a regular Python file at the pinned commit",
                    {"seq": fix.seq, "path": path[:200]},
                )
            if path not in sources:
                sources.append(path)
        if repro_path(fix.seq) in tree.entries:
            raise AppError(
                ErrorCode.PUBLISH_CONFLICT, "A repro test path already exists in the repository", {"seq": fix.seq}
            )
    return sources


def replay_fixes(originals: dict[str, str], fixes: list[FixToPublish]) -> dict[str, str]:
    """Re-apply the stored fixes, in order, to the files of the pinned commit, and prove the result is what was
    reviewed: each fix's diff must equal its stored diff byte for byte (pure).

    Files are edited as LF and written back as CRLF when the original used CRLF, as the fixer did.

    Args:
        originals: Files at the pinned commit (path to exact text).
        fixes: Fixes in the order they were accepted (``fix_order``).

    Returns:
        Changed files, path to their final text.

    Raises:
        AppError: PUBLISH_CONFLICT when an edit no longer applies, a diff differs from the stored one, or a final
            file does not parse.
    """
    crlf = {path: "\r\n" in text for path, text in originals.items()}
    current = {path: text.replace("\r\n", "\n") for path, text in originals.items()}
    for fix in fixes:
        try:
            edits = [CodeEdit.model_validate(edit) for edit in fix.edits]
        except ValidationError as exc:
            raise AppError(ErrorCode.PUBLISH_CONFLICT, "A stored edit is invalid", {"seq": fix.seq}) from exc
        paths = list(dict.fromkeys(edit.file for edit in edits))
        before = {path: current[path] for path in paths}
        for index, edit in enumerate(edits, start=1):
            current[edit.file], problem = apply_edit(current[edit.file], edit, index)
            if problem is not None:
                raise AppError(
                    ErrorCode.PUBLISH_CONFLICT, "A stored fix no longer applies", {"seq": fix.seq, "edit": index}
                )
        diff = "".join(
            unified_diff(path, before[path], current[path]) for path in paths if current[path] != before[path]
        )
        if diff != fix.diff:
            raise AppError(ErrorCode.PUBLISH_CONFLICT, "A fix does not reproduce the reviewed diff", {"seq": fix.seq})
    changed: dict[str, str] = {}
    for path, text in current.items():
        if text == originals[path].replace("\r\n", "\n"):
            continue
        try:
            ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise AppError(ErrorCode.PUBLISH_CONFLICT, "A fixed file does not parse", {"path": path}) from exc
        changed[path] = text.replace("\n", "\r\n") if crlf[path] else text
    return changed


def plain_line(text: str, max_chars: int = COMMIT_LINE_CHARS) -> str:
    """Render untrusted text as one plain line for a commit message: no control characters, and no ``@`` or ``#``
    that GitHub would turn into a mention or an issue link.

    Args:
        text: Untrusted text.
        max_chars: Longest result before the zero-width spaces.

    Returns:
        The line.
    """
    flat = flat_text(text, max_chars)
    return flat.replace("@", "@" + ZERO_WIDTH_SPACE).replace("#", "#" + ZERO_WIDTH_SPACE)


def bugs_word(count: int) -> str:
    """Pluralize "bug".

    Args:
        count: Number of bugs.

    Returns:
        ``bug`` or ``bugs``.
    """
    return "bug" if count == 1 else "bugs"


def build_commit_message(run: RunRecord, fixes: list[FixToPublish]) -> str:
    """Write the commit message from stored data only.

    Args:
        run: The run.
        fixes: Fixes to publish.

    Returns:
        Subject, a blank line, then one line per fix.
    """
    lines = [
        f"BugProof: fix {len(fixes)} confirmed {bugs_word(len(fixes))}",
        "",
        f"Run {run.id} on {run.commit_sha[:SHORT_SHA]}, approved by a human reviewer.",
        "Each fix makes its failing repro test pass without breaking the existing suite.",
        "",
        *(f"- {plain_line(f'{fix.file}: {fix.function}: {fix.claim}')}" for fix in fixes),
        "",
        f"Repro tests: {REPRO_DIR}/",
    ]
    return "\n".join(lines) + "\n"


def build_pr_body(run: RunRecord, report_markdown: str) -> str:
    """Put a short header above the escaped report, capped at GitHub's body limit.

    Args:
        run: The run.
        report_markdown: ``render_report_markdown`` output (already escaped and capped).

    Returns:
        The pull request body.
    """
    header = (
        f"> Draft pull request opened by BugProof after a human approved run `{run.id}`.\n"
        f"> The tests in `{REPRO_DIR}/` failed on `{run.commit_sha[:SHORT_SHA]}` and pass with these changes. "
        "Review every change before merging.\n\n"
    )
    body = header + report_markdown
    if len(body) > PR_BODY_LIMIT:
        body = body[: PR_BODY_LIMIT - len(PR_CUT_NOTE)] + PR_CUT_NOTE
    return body


def build_plan(
    run: RunRecord,
    fixes: list[FixToPublish],
    originals: dict[str, str],
    tree: BaseTree,
    report_markdown: str,
    settings: Settings,
) -> PublishPlan:
    """Decide exactly what the commit contains: the replayed fixes plus one repro test per fix (pure; parses code,
    so call it through ``asyncio.to_thread``).

    Args:
        run: The run.
        fixes: Fixes in ``fix_order``.
        originals: Files at the pinned commit that the fixes edit.
        tree: Pinned commit's tree (for file modes).
        report_markdown: Escaped report for the body.
        settings: Application settings (``publish_max_files``, ``publish_max_file_bytes``).

    Returns:
        The plan.

    Raises:
        AppError: PUBLISH_CONFLICT from ``replay_fixes``, or when the commit would exceed the file caps.
    """
    changed = replay_fixes(originals, fixes)
    files = [
        PlannedFile(path=path, mode=tree.entries[path].mode, content=text.encode("utf-8"))
        for path, text in changed.items()
    ]
    for fix in fixes:
        code = fix.repro_test if fix.repro_test.endswith("\n") else fix.repro_test + "\n"
        files.append(PlannedFile(path=repro_path(fix.seq), mode=BLOB_MODE, content=code.encode("utf-8")))
    if len(files) > settings.publish_max_files:
        raise AppError(
            ErrorCode.PUBLISH_CONFLICT,
            "Too many files to publish",
            {"files": len(files), "max": settings.publish_max_files},
        )
    for planned in files:
        if len(planned.content) > settings.publish_max_file_bytes:
            raise AppError(ErrorCode.PUBLISH_CONFLICT, "A file to publish is too large", {"path": planned.path})
    count = len(fixes)
    return PublishPlan(
        files=files,
        commit_message=build_commit_message(run, fixes),
        pr_title=f"BugProof: fix {count} confirmed {bugs_word(count)}",
        pr_body=build_pr_body(run, report_markdown),
    )


def select_fixes(records: list[HypothesisRecord]) -> list[FixToPublish]:
    """Pick the accepted fixes of a run in the order they were applied (``fix_order``).

    Args:
        records: ``HypothesisRecord`` list from ``load_agent_progress``.

    Returns:
        Fixes with their edits, diff and repro test.
    """
    chosen = sorted(
        (
            record
            for record in records
            if record.status in PROVEN
            and record.seq
            and record.repro_test
            and record.fix is not None
            and record.fix.status == FixStatus.FIXED
            and record.fix.edits
            and record.fix.diff
        ),
        key=fix_order,
    )
    return [
        FixToPublish(
            seq=record.seq,
            file=record.hypothesis.file,
            function=record.hypothesis.function,
            claim=record.hypothesis.claim,
            edits=[edit.model_dump() for edit in record.fix.edits],
            diff=record.fix.diff,
            repro_test=record.repro_test,
        )
        for record in chosen
    ]


async def ensure_ref(
    client: httpx.AsyncClient,
    repo: RepoRef,
    branch: str,
    commit_sha: str,
    known_sha: str | None,
    settings: Settings,
    pacer: WritePacer,
    clock: Clock,
    sleep: Sleeper,
) -> tuple[str, bool]:
    """Create the branch at our commit, or reuse it when it already points at a commit of ours.

    Args:
        client: Publish client.
        repo: Target repository.
        branch: ``bugproof/<run-id>``.
        commit_sha: The commit built now.
        known_sha: The commit an earlier attempt stored, if any.
        settings: Application settings.
        pacer: Write pacing state.
        clock: Monotonic clock.
        sleep: Sleep function.

    Returns:
        The commit the branch points at, and True when the branch already existed.

    Raises:
        AppError: PUBLISH_CONFLICT when the branch exists at a commit that is not ours; others from
            ``publish_error``.
    """
    body = {"ref": f"refs/heads/{branch}", "sha": commit_sha}
    response = await github_write(client, repo_api_path(repo, "git", "refs"), repo, body, settings, pacer, clock, sleep)
    if response.is_success:
        return commit_sha, False
    if response.status_code != 422:
        raise publish_error(response, repo, "create_ref", settings)
    data = await github_read(
        client, repo_api_path(repo, "git", "ref", "heads", branch), repo, "read_ref", settings, sleep
    )
    existing = data.get("object", {}).get("sha") if isinstance(data, dict) else None
    if existing is not None and existing in {commit_sha, known_sha}:
        return existing, True
    raise AppError(
        ErrorCode.PUBLISH_CONFLICT,
        "The branch already exists and points at a commit BugProof did not make",
        {"branch": branch},
    )


def parse_pull(data: Any) -> PullRequestRef:
    """Read a pull request's number and URL.

    Args:
        data: One pull request object.

    Returns:
        PullRequestRef.

    Raises:
        AppError: UPSTREAM_FAILED for an unexpected shape.
    """
    try:
        return PullRequestRef(
            number=data["number"], url=data["html_url"], draft=data.get("draft"), state=data.get("state")
        )
    except (AttributeError, KeyError, TypeError, ValidationError) as exc:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an unexpected pull request") from exc


async def find_pull(
    client: httpx.AsyncClient, repo: RepoRef, owner: str, branch: str, settings: Settings, sleep: Sleeper
) -> PullRequestRef | None:
    """Find an existing pull request from the branch, open or closed.

    Args:
        client: Publish client.
        repo: Target repository.
        owner: Owner of the head branch (the repository owner).
        branch: Head branch.
        settings: Application settings.
        sleep: Sleep function.

    Returns:
        The newest pull request from the branch, or None.
    """
    data = await github_read(
        client,
        repo_api_path(repo, "pulls"),
        repo,
        "find_pull",
        settings,
        sleep,
        params={"head": f"{owner}:{branch}", "state": "all", "per_page": PULLS_PAGE},
    )
    if not isinstance(data, list):
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an unexpected pull request list")
    return parse_pull(data[0]) if data else None


async def ensure_pull(
    client: httpx.AsyncClient,
    repo: RepoRef,
    access: RepoAccess,
    branch: str,
    plan: PublishPlan,
    settings: Settings,
    pacer: WritePacer,
    clock: Clock,
    sleep: Sleeper,
) -> tuple[PullRequestRef, bool]:
    """Open the draft pull request, or reuse the one already opened from the branch (never a second one).

    Args:
        client: Publish client.
        repo: Target repository.
        access: Repository access (default branch).
        branch: Head branch.
        plan: Title and body.
        settings: Application settings.
        pacer: Write pacing state.
        clock: Monotonic clock.
        sleep: Sleep function.

    Returns:
        The pull request, and True when it already existed.

    Raises:
        AppError: PUBLISH_CONFLICT when GitHub refuses the draft (for example drafts are not available on the
            repository's plan); others from ``publish_error``.
    """
    owner = access.full_name.partition("/")[0]
    existing = await find_pull(client, repo, owner, branch, settings, sleep)
    if existing is not None:
        return existing, True
    body = {
        "title": plan.pr_title,
        "head": branch,
        "base": access.default_branch,
        "body": plan.pr_body,
        "draft": True,
        "maintainer_can_modify": False,
    }
    response = await github_write(client, repo_api_path(repo, "pulls"), repo, body, settings, pacer, clock, sleep)
    if response.is_success:
        return parse_pull(read_json(response, "create_pull")), False
    if response.status_code == 422:
        existing = await find_pull(client, repo, owner, branch, settings, sleep)
        if existing is not None:
            return existing, True
    raise publish_error(response, repo, "create_pull", settings)


async def create_object(
    client: httpx.AsyncClient,
    repo: RepoRef,
    kind: str,
    body: dict[str, Any],
    settings: Settings,
    pacer: WritePacer,
    clock: Clock,
    sleep: Sleeper,
) -> str:
    """Create a git object (blob, tree or commit); these are content-addressed, so a retry is harmless.

    Args:
        client: Publish client.
        repo: Target repository.
        kind: ``blobs``, ``trees`` or ``commits``.
        body: JSON body.
        settings: Application settings.
        pacer: Write pacing state.
        clock: Monotonic clock.
        sleep: Sleep function.

    Returns:
        The new object's SHA.

    Raises:
        AppError: From ``publish_error``; UPSTREAM_FAILED for an unexpected answer.
    """
    response = await github_write(client, repo_api_path(repo, "git", kind), repo, body, settings, pacer, clock, sleep)
    if not response.is_success:
        raise publish_error(response, repo, f"create_{kind}", settings)
    data = read_json(response, f"create_{kind}")
    sha = data.get("sha") if isinstance(data, dict) else None
    if not isinstance(sha, str) or len(sha) != 40:
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub returned an unexpected object", {"step": f"create_{kind}"})
    return sha


async def push_plan(
    client: httpx.AsyncClient,
    repo: RepoRef,
    run: RunRecord,
    publication: PublicationRecord,
    plan: PublishPlan,
    access: RepoAccess,
    identity: CommitIdentity,
    tree_sha: str,
    settings: Settings,
    save: Saver,
    clock: Clock,
    sleep: Sleeper,
) -> PublishResult:
    """Write the plan with the Git Data API: blobs, a tree on top of the pinned commit's tree, a commit whose parent
    is the pinned commit, the branch, then the draft pull request. Every step is safe to repeat.

    The commit's author and committer dates are the publication's ``created_at``, so a retry builds the same commit
    SHA.

    Args:
        client: Publish client.
        repo: Target repository.
        run: The run.
        publication: The publish job.
        plan: What to commit and the pull request text.
        access: Repository access.
        identity: Commit author.
        tree_sha: Root tree SHA of the pinned commit.
        settings: Application settings.
        save: Stores a fenced checkpoint; raises LEASE_LOST when the lease moved on.
        clock: Monotonic clock for pacing.
        sleep: Sleep function.

    Returns:
        Where the change landed.

    Raises:
        AppError: From any step.
    """
    pacer = WritePacer()
    entries = []
    for planned in plan.files:
        blob = {"content": base64.b64encode(planned.content).decode("ascii"), "encoding": "base64"}
        sha = await create_object(client, repo, "blobs", blob, settings, pacer, clock, sleep)
        entries.append({"path": planned.path, "mode": planned.mode, "type": "blob", "sha": sha})
    tree = await create_object(
        client, repo, "trees", {"base_tree": tree_sha, "tree": entries}, settings, pacer, clock, sleep
    )
    signature = {**identity.model_dump(), "date": iso_utc(publication.created_at)}
    commit_body = {
        "message": plan.commit_message,
        "tree": tree,
        "parents": [run.commit_sha],
        "author": signature,
        "committer": signature,
    }
    commit_sha = await create_object(client, repo, "commits", commit_body, settings, pacer, clock, sleep)
    if publication.commit_sha is not None and publication.commit_sha != commit_sha:
        logger.warning("publish_commit_changed", extra={"repo": repo.full_name})
    branch_sha, reused_ref = await ensure_ref(
        client, repo, publication.branch, commit_sha, publication.commit_sha, settings, pacer, clock, sleep
    )
    await save({"base_branch": access.default_branch, "commit_sha": branch_sha})
    pull, reused_pr = await ensure_pull(client, repo, access, publication.branch, plan, settings, pacer, clock, sleep)
    await save({"pr_number": pull.number, "pr_url": pull.url})
    return PublishResult(
        base_branch=access.default_branch,
        commit_sha=branch_sha,
        pr_number=pull.number,
        pr_url=pull.url,
        reused_ref=reused_ref,
        reused_pr=reused_pr,
    )


def iso_utc(moment: datetime) -> str:
    """Format a timestamp for the Git Data API, whole seconds in UTC.

    Args:
        moment: Aware datetime.

    Returns:
        For example ``2026-12-12T10:00:00Z``.
    """
    return moment.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


async def fetch_sources(
    client: httpx.AsyncClient, repo: RepoRef, tree: BaseTree, paths: list[str], settings: Settings, sleep: Sleeper
) -> dict[str, str]:
    """Download the files the fixes edit, at the pinned commit, through the blobs API.

    Args:
        client: Publish client.
        repo: Target repository.
        tree: Pinned commit's tree.
        paths: Paths from ``check_paths``.
        settings: Application settings.
        sleep: Sleep function.

    Returns:
        Path to exact text.

    Raises:
        AppError: From ``decode_blob`` or the request.
    """
    originals: dict[str, str] = {}
    for path in paths:
        entry = tree.entries[path]
        if entry.size is not None and entry.size > settings.publish_max_file_bytes:
            raise AppError(ErrorCode.PUBLISH_CONFLICT, "A file to change is too large", {"path": path})
        data = await github_read(
            client, repo_api_path(repo, "git", "blobs", entry.sha), repo, "read_blob", settings, sleep
        )
        originals[path] = decode_blob(data, path, settings)
    return originals


async def publish_to_github(
    client: httpx.AsyncClient,
    run: RunRecord,
    publication: PublicationRecord,
    fixes: list[FixToPublish],
    report_markdown: str,
    settings: Settings,
    save: Saver,
    clock: Clock = time.monotonic,
    sleep: Sleeper = asyncio.sleep,
) -> PublishResult:
    """Check the token's access, rebuild the reviewed changes from the pinned commit and open the draft pull request.

    Order: ``GET /repos`` (push access, not archived, default branch) before anything else, the token owner's
    identity, the pinned tree, the edited files, the plan (every check that can refuse runs before the first write),
    then the paced writes.

    Args:
        client: Publish client.
        run: The run.
        publication: Claimed publish job.
        fixes: Accepted fixes in ``fix_order``.
        report_markdown: Escaped report for the pull request body.
        settings: Worker settings.
        save: Stores a fenced checkpoint.
        clock: Monotonic clock for pacing.
        sleep: Sleep function.

    Returns:
        Where the change landed.

    Raises:
        AppError: PUBLISH_NO_ACCESS, PUBLISH_CONFLICT, REPO_LIMIT_EXCEEDED, GITHUB_RATE_LIMITED, UPSTREAM_FAILED,
            LEASE_LOST.
    """
    repo = repo_ref(publication.repo_full_name)
    access = parse_repo_access(await github_read(client, repo_api_path(repo), repo, "read_repo", settings, sleep))
    check_repo_access(access, run.repo_full_name, publication.branch)
    identity = parse_identity(await github_read(client, "/user", repo, "read_user", settings, sleep))
    tree = parse_base_tree(
        await github_read(
            client,
            repo_api_path(repo, "git", "trees", run.commit_sha),
            repo,
            "read_tree",
            settings,
            sleep,
            params={"recursive": "1"},
        )
    )
    paths = check_paths(fixes, tree)
    originals = await fetch_sources(client, repo, tree, paths, settings, sleep)
    plan = await asyncio.to_thread(build_plan, run, fixes, originals, tree, report_markdown, settings)
    result = await push_plan(
        client, repo, run, publication, plan, access, identity, tree.sha, settings, save, clock, sleep
    )
    logger.info(
        "publish_done",
        extra={
            "repo": repo.full_name,
            "pr_number": result.pr_number,
            "files": len(plan.files),
            "reused_ref": result.reused_ref,
            "reused_pr": result.reused_pr,
        },
    )
    return result


async def publish_run(
    engine: AsyncEngine,
    client: httpx.AsyncClient | None,
    publication: PublicationRecord,
    settings: Settings,
    save: Saver,
    clock: Clock = time.monotonic,
    sleep: Sleeper = asyncio.sleep,
) -> PublishResult:
    """The publish job (plain code; no LLM is involved): settings gates, token present, accepted fixes and the
    escaped report loaded from the database, then ``publish_to_github``.

    Args:
        engine: Shared engine.
        client: Publish client, or None without a token.
        publication: Claimed publish job.
        settings: Worker settings.
        save: Stores a fenced checkpoint.
        clock: Monotonic clock for pacing.
        sleep: Sleep function.

    Returns:
        Where the change landed.

    Raises:
        AppError: PUBLISH_DISABLED, REPO_NOT_ALLOWED, PUBLISH_NO_ACCESS, NOTHING_TO_PUBLISH, RUN_NOT_FOUND, and
            everything ``publish_to_github`` raises.
    """
    ensure_publish_allowed(publication.repo_full_name, settings)
    if client is None:
        raise AppError(ErrorCode.PUBLISH_NO_ACCESS, "No GitHub publish token is configured on the worker")
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, publication.run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(publication.run_id)})
        _, records = await load_agent_progress(conn, publication.run_id)
    fixes = select_fixes(records)
    if not fixes:
        raise AppError(ErrorCode.NOTHING_TO_PUBLISH, "The run has no accepted fix", {"run_id": str(run.id)})
    report = await get_run_report(engine, run.id, settings)
    report_markdown = await asyncio.to_thread(render_report_markdown, report, settings)
    return await publish_to_github(client, run, publication, fixes, report_markdown, settings, save, clock, sleep)
