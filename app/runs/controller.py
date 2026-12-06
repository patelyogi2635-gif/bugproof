import base64
import binascii
import json
import logging
from datetime import datetime
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.core.logging import run_id_var
from app.repos.controller import inspect_repo
from app.runs.model import (
    ALLOWED_TRANSITIONS,
    EventType,
    RunCreate,
    RunOut,
    RunPage,
    RunRecord,
    RunStatus,
)
from app.runs.repository import (
    append_event,
    find_reusable_run,
    get_run,
    insert_run,
    list_runs_page,
    lock_run_key,
    run_lock_key,
    transition_status,
)

logger = logging.getLogger(__name__)

GITHUB_WEB_URL = "https://github.com"
SHORT_SHA_LENGTH = 12
INVALID_CURSOR_MESSAGE = "Invalid pagination cursor"


def can_transition(current: RunStatus, target: RunStatus) -> bool:
    """Tell whether the state machine allows a move.

    Args:
        current: State the run is in.
        target: State to move to.

    Returns:
        True when ``target`` is reachable from ``current`` in one step.
    """
    return target in ALLOWED_TRANSITIONS[current]


def allowed_sources(target: RunStatus) -> frozenset[RunStatus]:
    """List the states a run may be in to move to ``target``.

    Args:
        target: State to move to.

    Returns:
        States from which the move is allowed; empty for a state nothing can move to.
    """
    return frozenset(status for status in RunStatus if can_transition(status, target))


def to_run_out(record: RunRecord) -> RunOut:
    """Convert a stored run into the API shape, dropping internal columns such as ``event_seq``.

    Args:
        record: Stored run.

    Returns:
        RunOut.
    """
    return RunOut.model_validate(record.model_dump())


def encode_cursor(created_at: datetime, run_id: UUID) -> str:
    """Encode the position after the last row of a page as an opaque string.

    The cursor is not signed: editing it only moves the page position, it never reveals other data.

    Args:
        created_at: ``created_at`` of the last row.
        run_id: ``id`` of the last row.

    Returns:
        URL-safe base64 text without padding.
    """
    raw = json.dumps({"c": created_at.isoformat(), "i": str(run_id)}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    """Decode a cursor made by ``encode_cursor``.

    Args:
        cursor: Cursor from a previous page.

    Returns:
        ``(created_at, id)`` of the last row of the previous page.

    Raises:
        AppError: VALIDATION_ERROR when the cursor is malformed.
    """
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        created_at = datetime.fromisoformat(data["c"])
        run_id = UUID(data["i"])
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, INVALID_CURSOR_MESSAGE, {"field": "cursor"}) from exc
    if created_at.tzinfo is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, INVALID_CURSOR_MESSAGE, {"field": "cursor"})
    return created_at, run_id


def resolve_page_size(limit: int | None, settings: Settings) -> int:
    """Apply the default page size and enforce the maximum.

    Args:
        limit: Requested page size, or None for the default.
        settings: Application settings (``runs_page_default``, ``runs_page_max``).

    Returns:
        Page size to use.

    Raises:
        AppError: VALIDATION_ERROR when ``limit`` is outside ``1..runs_page_max``.
    """
    if limit is None:
        return min(settings.runs_page_default, settings.runs_page_max)
    if not 1 <= limit <= settings.runs_page_max:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            f"limit must be between 1 and {settings.runs_page_max}",
            {"field": "limit", "max": settings.runs_page_max},
        )
    return limit


async def create_run(
    engine: AsyncEngine, client: httpx.AsyncClient, body: RunCreate, settings: Settings
) -> tuple[RunOut, bool]:
    """Create a run for a pinned commit, or return the recent run for the same commit.

    The GitHub inspection happens before any transaction opens, so no pooled connection waits on the network.
    An advisory lock on ``repo@sha`` makes concurrent identical requests produce exactly one run.

    Args:
        engine: Shared engine.
        client: Shared GitHub API client.
        body: Repository URL and optional ref.
        settings: Application settings.

    Returns:
        The run and True when it was created, or the reused run and False.

    Raises:
        AppError: From the inspection (invalid URL, repo not found, limits, rate limit) or DB_UNAVAILABLE.
    """
    inspection = await inspect_repo(client, body.repo_url, body.ref, settings)
    full_name = inspection.metadata.full_name
    sha = inspection.commit_sha
    async with transaction(engine, settings) as conn:
        await lock_run_key(conn, run_lock_key(full_name, sha))
        run = await find_reusable_run(conn, full_name, sha, settings.run_dedupe_window_s)
        created = run is None
        if run is None:
            run = await insert_run(conn, uuid4(), full_name, f"{GITHUB_WEB_URL}/{full_name}", inspection.ref, sha)
            await append_event(conn, run.id, EventType.RUN_CREATED, {"commit_sha": sha, "ref": inspection.ref})
    run_id_var.set(str(run.id))
    logger.info(
        "run_created" if created else "run_reused",
        extra={"repo": full_name, "commit_sha": sha[:SHORT_SHA_LENGTH], "status": run.status.value},
    )
    return to_run_out(run), created


async def get_run_or_404(engine: AsyncEngine, run_id: UUID, settings: Settings) -> RunOut:
    """Load one run.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        settings: Application settings.

    Returns:
        The run.

    Raises:
        AppError: RUN_NOT_FOUND when no run has this ID.
    """
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run_id)
    if record is None:
        raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
    return to_run_out(record)


async def list_runs(
    engine: AsyncEngine,
    settings: Settings,
    limit: int | None = None,
    cursor: str | None = None,
    status: RunStatus | None = None,
) -> RunPage:
    """List runs newest first, one keyset page at a time.

    Args:
        engine: Shared engine.
        settings: Application settings.
        limit: Page size; the configured default when None.
        cursor: ``next_cursor`` of the previous page, or None for the first page.
        status: Only runs in this state, when given.

    Returns:
        RunPage with the items and the cursor of the next page (None on the last page).

    Raises:
        AppError: VALIDATION_ERROR for a bad limit, or a cursor that is malformed or longer than
            ``run_cursor_max_chars``.
    """
    size = resolve_page_size(limit, settings)
    if cursor and len(cursor) > settings.run_cursor_max_chars:
        raise AppError(ErrorCode.VALIDATION_ERROR, INVALID_CURSOR_MESSAGE, {"field": "cursor"})
    after = decode_cursor(cursor) if cursor else None
    async with transaction(engine, settings) as conn:
        records = await list_runs_page(conn, size + 1, after, status)
    page = records[:size]
    next_cursor = encode_cursor(page[-1].created_at, page[-1].id) if len(records) > size else None
    return RunPage(items=[to_run_out(record) for record in page], next_cursor=next_cursor)


async def transition_run(
    engine: AsyncEngine,
    run_id: UUID,
    target: RunStatus,
    settings: Settings,
    error_code: str | None = None,
    error_message: str | None = None,
) -> RunOut:
    """Move a run to a new state and record a ``status_changed`` event in the same transaction.

    For moves outside the worker's lease, such as failing a queued run. Runs start only through the worker's
    claim, so ``running`` is never a valid target here. The move is a compare-and-set, so of two concurrent
    callers only one wins.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        target: State to move to.
        settings: Application settings.
        error_code: Error code to store when moving to ``failed``.
        error_message: Client-safe message to store when moving to ``failed``.

    Returns:
        The updated run.

    Raises:
        AppError: RUN_NOT_FOUND for an unknown run; INVALID_RUN_TRANSITION when the target is ``running``, or the
            state machine does not allow the move from the run's current state (or another caller moved it first).
    """
    if target == RunStatus.RUNNING:
        raise AppError(
            ErrorCode.INVALID_RUN_TRANSITION,
            "Runs start only when a worker claims them",
            {"run_id": str(run_id), "to": target.value},
        )
    async with transaction(engine, settings) as conn:
        record = await transition_status(conn, run_id, target, allowed_sources(target), error_code, error_message)
        if record is None:
            current = await get_run(conn, run_id)
            if current is None:
                raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
            raise AppError(
                ErrorCode.INVALID_RUN_TRANSITION,
                f"Cannot move a run from {current.status.value} to {target.value}",
                {"run_id": str(run_id), "from": current.status.value, "to": target.value},
            )
        data = {"status": target.value} | ({"error_code": error_code} if error_code else {})
        await append_event(conn, run_id, EventType.STATUS_CHANGED, data)
    run_id_var.set(str(run_id))
    logger.info("run_status_changed", extra={"status": target.value})
    return to_run_out(record)
