import asyncio
import base64
import binascii
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.agent.repository import get_finding_with_evidence
from app.auth.model import CurrentUser, QuotaOut
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import RETRY_AFTER_DETAIL, AppError, ErrorCode
from app.core.logging import run_id_var
from app.repomap.controller import render_repo_map
from app.repomap.model import REPO_MAP_SCHEMA_VERSION, RepoMap
from app.repomap.repository import get_cached_map
from app.repos.controller import check_repo_tree, resolve_repo
from app.runs.model import (
    ALLOWED_TRANSITIONS,
    SETTLED_STATUSES,
    BaselineOut,
    EventType,
    FindingDetail,
    FindingEvidenceOut,
    FindingFixOut,
    FindingPage,
    FindingSource,
    FindingStatus,
    RunCreate,
    RunEvent,
    RunMapOut,
    RunOut,
    RunPage,
    RunRecord,
    RunStatus,
)
from app.runs.repository import (
    GLOBAL_RUN_LOCK_KEY,
    append_event,
    count_queued,
    count_runs_since,
    find_reusable_run,
    get_run,
    insert_run,
    list_events,
    list_findings_page,
    list_runs_page,
    lock_run_key,
    run_lock_key,
    transition_status,
)
from app.sandbox.model import StoredBaseline, TestOutcome
from app.sandbox.repository import get_baseline
from app.scanners.model import ScanSummary, ScanTool, Severity

logger = logging.getLogger(__name__)

GITHUB_WEB_URL = "https://github.com"
SHORT_SHA_LENGTH = 12
INVALID_CURSOR_MESSAGE = "Invalid pagination cursor"
MAX_EVENT_ID_DIGITS = 10
MAX_SEQ = 2**31 - 1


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


def utc_day_start(now: datetime) -> datetime:
    """Return the start of the UTC day that contains ``now``; quotas count runs from there.

    Args:
        now: Aware datetime.

    Returns:
        Midnight UTC of that day.
    """
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def build_quota(used: int, per_day: int | None, now: datetime) -> QuotaOut:
    """Describe how many runs a user has left today.

    Args:
        used: Runs the user started today.
        per_day: Daily limit, or None for no limit.
        now: Current time.

    Returns:
        QuotaOut; ``remaining`` never goes below 0.
    """
    return QuotaOut(
        used_today=used,
        per_day=per_day,
        remaining=None if per_day is None else max(per_day - used, 0),
        resets_at=utc_day_start(now) + timedelta(days=1),
    )


def quota_exceeded(scope: str, limit: int, now: datetime) -> AppError:
    """Build the error for a used-up daily quota, with Retry-After set to the next UTC midnight.

    Args:
        scope: ``user`` or ``global``.
        limit: The limit that was reached.
        now: Current time.

    Returns:
        AppError QUOTA_EXCEEDED.
    """
    resets_at = utc_day_start(now) + timedelta(days=1)
    message = (
        "You have used today's runs; try again tomorrow"
        if scope == "user"
        else "The demo has used today's runs for everyone; try again tomorrow"
    )
    return AppError(
        ErrorCode.QUOTA_EXCEEDED,
        message,
        {
            "scope": scope,
            "limit": limit,
            "resets_at": resets_at.isoformat(),
            RETRY_AFTER_DETAIL: max(int((resets_at - now).total_seconds()), 1),
        },
    )


async def ensure_run_quota(conn: AsyncConnection, user: CurrentUser, settings: Settings) -> None:
    """Refuse a new run when the user's or everyone's daily quota is used up. Admins skip the per-user quota.

    Args:
        conn: Connection inside an open transaction. Holding the user's and the global creation lock makes the
            count race-free; without them it is only a fast early check.
        user: User who starts the run.
        settings: Application settings (``runs_per_user_per_day``, ``runs_global_per_day``).

    Raises:
        AppError: QUOTA_EXCEEDED (429) with ``retry_after_s``.
    """
    now = datetime.now(UTC)
    since = utc_day_start(now)
    per_user = settings.runs_per_user_per_day
    if per_user is not None and not user.is_admin and await count_runs_since(conn, since, user.id) >= per_user:
        logger.info("run_quota_exceeded", extra={"scope": "user", "limit": per_user})
        raise quota_exceeded("user", per_user, now)
    total = settings.runs_global_per_day
    if total is not None and await count_runs_since(conn, since) >= total:
        logger.warning("run_quota_exceeded", extra={"scope": "global", "limit": total})
        raise quota_exceeded("global", total, now)


async def get_quota(engine: AsyncEngine, user: CurrentUser, settings: Settings) -> QuotaOut:
    """Report the user's runs today and how many are left.

    Args:
        engine: Shared engine.
        user: Logged-in user.
        settings: Application settings.

    Returns:
        QuotaOut; admins have no per-user limit.
    """
    now = datetime.now(UTC)
    async with transaction(engine, settings) as conn:
        used = await count_runs_since(conn, utc_day_start(now), user.id)
    return build_quota(used, None if user.is_admin else settings.runs_per_user_per_day, now)


async def create_run(
    engine: AsyncEngine, client: httpx.AsyncClient, body: RunCreate, user: CurrentUser, settings: Settings
) -> tuple[RunOut, bool]:
    """Create a run for a pinned commit, or return the user's recent run for the same commit.

    GitHub cost: resolving the commit takes two calls. A reusable run is returned right after them, so the heavy
    recursive tree listing is only fetched when a new run is really created. No transaction is open during any
    GitHub call. The user's advisory lock (then the global one, always in that order) makes reuse, the daily quotas
    and the queue cap race-free: concurrent identical requests produce exactly one run, and a quota is never
    overrun. A reused run does not count against the quota.

    Args:
        engine: Shared engine.
        client: Shared GitHub API client.
        body: Repository URL and optional ref.
        user: User who starts the run; they own it.
        settings: Application settings.

    Returns:
        The run and True when it was created, or the reused run and False.

    Raises:
        AppError: From GitHub (invalid URL, repo not found, limits, rate limit), QUOTA_EXCEEDED, SERVER_BUSY when
            ``max_queued_runs`` runs are already waiting, or DB_UNAVAILABLE.
    """
    resolved = await resolve_repo(client, body.repo_url, body.ref, settings)
    full_name = resolved.metadata.full_name
    sha = resolved.commit_sha
    async with transaction(engine, settings) as conn:
        run = await find_reusable_run(conn, user.id, full_name, sha, settings.run_dedupe_window_s)
        if run is None:
            await ensure_run_quota(conn, user, settings)
    if run is None:
        inspection = await check_repo_tree(client, resolved, settings)
        async with transaction(engine, settings) as conn:
            await lock_run_key(conn, run_lock_key(user.id))
            await lock_run_key(conn, GLOBAL_RUN_LOCK_KEY)
            run = await find_reusable_run(conn, user.id, full_name, sha, settings.run_dedupe_window_s)
            created = run is None
            if run is None:
                await ensure_run_quota(conn, user, settings)
                await ensure_queue_capacity(conn, settings)
                run = await insert_run(
                    conn, uuid4(), full_name, f"{GITHUB_WEB_URL}/{full_name}", inspection.ref, sha, user.id
                )
                await append_event(conn, run.id, EventType.RUN_CREATED, {"commit_sha": sha, "ref": inspection.ref})
    else:
        created = False
    run_id_var.set(str(run.id))
    logger.info(
        "run_created" if created else "run_reused",
        extra={"repo": full_name, "commit_sha": sha[:SHORT_SHA_LENGTH], "status": run.status.value},
    )
    return to_run_out(run), created


async def ensure_queue_capacity(conn: AsyncConnection, settings: Settings) -> None:
    """Refuse new runs while ``max_queued_runs`` runs are already waiting (backpressure).

    Args:
        conn: Connection inside the run-creating transaction.
        settings: Application settings.

    Raises:
        AppError: SERVER_BUSY with ``retry_after_s``.
    """
    waiting = await count_queued(conn)
    if waiting >= settings.max_queued_runs:
        logger.warning("run_queue_full", extra={"queued": waiting, "max": settings.max_queued_runs})
        raise AppError(
            ErrorCode.SERVER_BUSY,
            "Too many runs are waiting, try again later",
            {RETRY_AFTER_DETAIL: settings.server_busy_retry_after_s},
        )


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
    owner_id: UUID | None = None,
) -> RunPage:
    """List runs newest first, one keyset page at a time.

    Args:
        engine: Shared engine.
        settings: Application settings.
        limit: Page size; the configured default when None.
        cursor: ``next_cursor`` of the previous page, or None for the first page.
        status: Only runs in this state, when given.
        owner_id: Only this user's runs; None lists every run (admins only).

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
        records = await list_runs_page(conn, size + 1, after, status, owner_id)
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


def resolve_start_seq(last_event_id: str | None, after: int | None) -> int:
    """Pick where an event stream starts: after the browser's ``Last-Event-ID``, else after ``?after=``, else 0.

    Args:
        last_event_id: ``Last-Event-ID`` header sent by an ``EventSource`` when it reconnects.
        after: ``after`` query parameter for the first connection.

    Returns:
        Sequence number; events with a larger ``seq`` are sent.

    Raises:
        AppError: VALIDATION_ERROR when the header is not a non-negative integer of at most 10 digits.
    """
    if last_event_id is None:
        return after or 0
    value = last_event_id.strip()
    if not value.isascii() or not value.isdigit() or len(value) > MAX_EVENT_ID_DIGITS:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid Last-Event-ID", {"field": "Last-Event-ID"})
    return int(value)


def format_sse_event(event: RunEvent) -> str:
    """Render one stored event as a Server-Sent Events frame.

    Args:
        event: Stored event.

    Returns:
        ``id``, ``event`` and one-line JSON ``data`` fields, ended by a blank line.
    """
    payload = {"run_id": str(event.run_id), "seq": event.seq, "data": event.data, "at": event.created_at.isoformat()}
    return f"id: {event.seq}\nevent: {event.type.value}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


def format_sse_error(error: AppError) -> str:
    """Render a server-side failure inside an open stream, where an HTTP error status is no longer possible.

    Args:
        error: The failure.

    Returns:
        An ``error`` frame without an ``id``, so the client's resume position is unchanged.
    """
    payload = {"code": error.code.value, "message": error.message}
    return f"event: error\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def poll_run_events(
    engine: AsyncEngine, run_id: UUID, after_seq: int, settings: Settings
) -> tuple[RunStatus | None, list[RunEvent]]:
    """Read the run's status and its next events in one short transaction.

    The status is read first: a run's final events commit together with its terminal status, so once a terminal
    status is visible, every event of the run is visible to the event query that follows.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        after_seq: Last sequence number already sent.
        settings: Application settings (``sse_batch_size``).

    Returns:
        The run's status (None when the run is gone) and up to ``sse_batch_size`` events.
    """
    async with transaction(engine, settings) as conn:
        record = await get_run(conn, run_id)
        events = await list_events(conn, run_id, after_seq, settings.sse_batch_size)
    return (record.status if record else None), events


async def stream_run_events(
    engine: AsyncEngine,
    run_id: UUID,
    after_seq: int,
    settings: Settings,
    is_disconnected: Callable[[], Awaitable[bool]],
    open_streams: set[object],
    viewer: UUID | None = None,
) -> AsyncIterator[str]:
    """Stream a run's events as SSE frames until the run is finished and every event is sent.

    No database connection is held between polls: each poll is its own short transaction and the sleep happens
    outside it. The stream also ends after ``sse_max_stream_s`` (the browser reconnects with ``Last-Event-ID``),
    when the client disconnects, or with an ``error`` frame when the database fails.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        after_seq: Send only events after this sequence number.
        settings: Application settings (``sse_*``).
        is_disconnected: Tells whether the client went away.
        open_streams: Registry of open streams in this process, for the ``sse_max_streams`` and
            ``sse_streams_per_user`` caps.
        viewer: User who opened the stream, counted against ``sse_streams_per_user``.

    Yields:
        SSE frames: ``retry`` once, then events, and ``: ping`` comments while idle.
    """
    marker = (viewer, object())
    open_streams.add(marker)
    try:
        yield f"retry: {settings.sse_retry_ms}\n\n"
        started = time.monotonic()
        last_sent = started
        while not await is_disconnected():
            try:
                status, events = await poll_run_events(engine, run_id, after_seq, settings)
            except AppError as exc:
                yield format_sse_error(exc)
                return
            for event in events:
                yield format_sse_event(event)
                after_seq = event.seq
                last_sent = time.monotonic()
            drained = len(events) < settings.sse_batch_size
            if status is None or (status in SETTLED_STATUSES and drained):
                return
            if not drained:
                continue
            now = time.monotonic()
            if now - started >= settings.sse_max_stream_s:
                return
            if now - last_sent >= settings.sse_keepalive_s:
                yield ": ping\n\n"
                last_sent = now
            await asyncio.sleep(settings.sse_poll_interval_s)
    finally:
        open_streams.discard(marker)


def ensure_stream_capacity(open_streams: set[object], settings: Settings, viewer: UUID | None = None) -> None:
    """Refuse a new event stream when this process already serves ``sse_max_streams``, or the user already has
    ``sse_streams_per_user`` open.

    Args:
        open_streams: Registry of open streams in this process; entries are ``(viewer, marker)`` pairs.
        settings: Application settings.
        viewer: User who asks for the stream.

    Raises:
        AppError: SERVER_BUSY with ``retry_after_s``.
    """
    if len(open_streams) >= settings.sse_max_streams:
        raise AppError(
            ErrorCode.SERVER_BUSY,
            "Too many open event streams, try again shortly",
            {RETRY_AFTER_DETAIL: settings.server_busy_retry_after_s},
        )
    mine = sum(1 for entry in open_streams if isinstance(entry, tuple) and entry[0] == viewer)
    if viewer is not None and mine >= settings.sse_streams_per_user:
        raise AppError(
            ErrorCode.SERVER_BUSY,
            "You have too many open progress streams; close another tab",
            {RETRY_AFTER_DETAIL: settings.server_busy_retry_after_s, "scope": "user"},
        )


def resolve_map_budget(budget: int | None, settings: Settings) -> int:
    """Apply the default render budget and enforce the API maximum.

    Args:
        budget: Requested token budget, or None for ``repomap_token_budget``.
        settings: Application settings.

    Returns:
        Budget to render with.

    Raises:
        AppError: VALIDATION_ERROR when ``budget`` is outside ``0..map_api_max_budget``.
    """
    if budget is None:
        return min(settings.repomap_token_budget, settings.map_api_max_budget)
    if not 0 <= budget <= settings.map_api_max_budget:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            f"budget must be between 0 and {settings.map_api_max_budget}",
            {"field": "budget", "max": settings.map_api_max_budget},
        )
    return budget


def build_run_map(run: RunRecord, map_json: str, budget: int, settings: Settings) -> RunMapOut:
    """Parse a stored map and render it within the budget (CPU work: call it in a thread).

    Args:
        run: Finished run.
        map_json: Canonical map JSON from the cache.
        budget: Token budget for the rendered text.
        settings: Application settings.

    Returns:
        RunMapOut.
    """
    repo_map = RepoMap.model_validate_json(map_json)
    rendered = render_repo_map(repo_map, budget, settings)
    return RunMapOut(
        run_id=run.id,
        commit_sha=run.commit_sha,
        schema_version=repo_map.schema_version,
        budget=budget,
        estimated_tokens=rendered.estimated_tokens,
        rendered=rendered.text,
        map=repo_map,
    )


async def get_run_map(engine: AsyncEngine, run_id: UUID, budget: int | None, settings: Settings) -> RunMapOut:
    """Return the repo map a run produced, with a token-budgeted rendering.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        budget: Token budget for the rendered text; the configured default when None.
        settings: Application settings.

    Returns:
        RunMapOut.

    Raises:
        AppError: RUN_NOT_FOUND; MAP_NOT_READY (409) while the run has no map yet, or when the stored map's schema
            is older than this code; VALIDATION_ERROR for a bad budget.
    """
    size = resolve_map_budget(budget, settings)
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        if run.map_config_hash is None or run.map_schema_version is None:
            raise AppError(
                ErrorCode.MAP_NOT_READY, "The run has no repo map yet", {"run_id": str(run_id), "status": run.status}
            )
        if run.map_schema_version != REPO_MAP_SCHEMA_VERSION:
            raise AppError(
                ErrorCode.MAP_NOT_READY,
                "The stored repo map uses an older schema; start a new run",
                {"run_id": str(run_id), "reason": "schema_outdated"},
            )
        map_json = await get_cached_map(conn, run.commit_sha, run.map_schema_version, run.map_config_hash)
    if map_json is None:
        raise AppError(
            ErrorCode.MAP_NOT_READY, "The stored repo map is gone; start a new run", {"reason": "map_missing"}
        )
    return await asyncio.to_thread(build_run_map, run, map_json, size, settings)


def build_baseline_out(baseline: StoredBaseline, outcome: TestOutcome | None) -> BaselineOut:
    """Shape a stored baseline for the API.

    Args:
        baseline: Stored baseline.
        outcome: Keep only test cases with this outcome; all when None.

    Returns:
        BaselineOut. Counts always describe the whole run, not the filtered list.
    """
    report = baseline.report
    tests = [case for case in report.tests if outcome is None or case.outcome == outcome]
    fields = report.model_dump(exclude={"container", "tests"})
    return BaselineOut(
        **fields,
        run_id=baseline.run_id,
        commit_sha=baseline.commit_sha,
        tests=tests,
        created_at=baseline.created_at,
        updated_at=baseline.updated_at,
    )


async def get_run_baseline(
    engine: AsyncEngine, run_id: UUID, outcome: TestOutcome | None, settings: Settings
) -> BaselineOut:
    """Return the test baseline a run recorded in the sandbox.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        outcome: Keep only test cases with this outcome; all when None.
        settings: Application settings.

    Returns:
        BaselineOut.

    Raises:
        AppError: RUN_NOT_FOUND; BASELINE_NOT_READY (409) while the run has no baseline (queued, running, or failed
            before the baseline).
    """
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        baseline = await get_baseline(conn, run_id)
    if baseline is None:
        raise AppError(
            ErrorCode.BASELINE_NOT_READY,
            "The run has no test baseline yet",
            {"run_id": str(run_id), "status": run.status.value},
        )
    return build_baseline_out(baseline, outcome)


def encode_seq_cursor(seq: int) -> str:
    """Encode the ``seq`` of the last finding of a page as an opaque string.

    Args:
        seq: ``seq`` of the last row.

    Returns:
        URL-safe base64 text without padding.
    """
    raw = json.dumps({"s": seq}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_seq_cursor(cursor: str, settings: Settings) -> int:
    """Decode a cursor made by ``encode_seq_cursor``.

    Args:
        cursor: Cursor from a previous page.
        settings: Application settings (``run_cursor_max_chars``).

    Returns:
        The ``seq`` to continue after.

    Raises:
        AppError: VALIDATION_ERROR when the cursor is too long or malformed.
    """
    if len(cursor) > settings.run_cursor_max_chars:
        raise AppError(ErrorCode.VALIDATION_ERROR, INVALID_CURSOR_MESSAGE, {"field": "cursor"})
    try:
        seq = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))["s"]
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, INVALID_CURSOR_MESSAGE, {"field": "cursor"}) from exc
    if isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq <= MAX_SEQ:
        raise AppError(ErrorCode.VALIDATION_ERROR, INVALID_CURSOR_MESSAGE, {"field": "cursor"})
    return seq


def resolve_findings_page_size(limit: int | None, settings: Settings) -> int:
    """Apply the default findings page size and enforce the maximum.

    Args:
        limit: Requested page size, or None for the default.
        settings: Application settings (``findings_page_default``, ``findings_page_max``).

    Returns:
        Page size to use.

    Raises:
        AppError: VALIDATION_ERROR when ``limit`` is outside ``1..findings_page_max``.
    """
    if limit is None:
        return min(settings.findings_page_default, settings.findings_page_max)
    if not 1 <= limit <= settings.findings_page_max:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            f"limit must be between 1 and {settings.findings_page_max}",
            {"field": "limit", "max": settings.findings_page_max},
        )
    return limit


async def get_run_findings(
    engine: AsyncEngine,
    run_id: UUID,
    settings: Settings,
    limit: int | None = None,
    cursor: str | None = None,
    severity: Severity | None = None,
    tool: ScanTool | None = None,
    rule_id: str | None = None,
    source: FindingSource | None = None,
    finding_status: FindingStatus | None = None,
) -> FindingPage:
    """Return one page of a run's findings (scanner leads, then agent hypotheses) with the scan and agent summary.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        settings: Application settings.
        limit: Page size; the configured default when None.
        cursor: ``next_cursor`` of the previous page, or None for the first page.
        severity: Only this severity, when given.
        tool: Only this scanner, when given.
        rule_id: Only this rule, when given.
        source: Only scanner or only agent findings, when given.
        finding_status: Only this status, when given.

    Returns:
        FindingPage. The summary counts describe the whole scan, not the filtered page.

    Raises:
        AppError: VALIDATION_ERROR for a bad limit or cursor; RUN_NOT_FOUND; SCAN_NOT_READY (409) while the run has
            no scan (queued, running, or failed before the scan).
    """
    size = resolve_findings_page_size(limit, settings)
    after = decode_seq_cursor(cursor, settings) if cursor else 0
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        if run.scan_summary is None:
            raise AppError(
                ErrorCode.SCAN_NOT_READY,
                "The run has no static scan yet",
                {"run_id": str(run_id), "status": run.status.value},
            )
        rows = await list_findings_page(conn, run_id, size + 1, after, severity, tool, rule_id, source, finding_status)
    page = rows[:size]
    return FindingPage(
        run_id=run.id,
        commit_sha=run.commit_sha,
        scan=ScanSummary.model_validate(run.scan_summary),
        agent_summary=run.agent_summary,
        items=page,
        next_cursor=encode_seq_cursor(page[-1].seq) if len(rows) > size else None,
    )


async def get_run_finding(engine: AsyncEngine, run_id: UUID, seq: int, settings: Settings) -> FindingDetail:
    """Return one finding with its verification record (repro test, failure output, cited evidence).

    Args:
        engine: Shared engine.
        run_id: Run ID.
        seq: Finding ``seq``.
        settings: Application settings.

    Returns:
        The finding; ``evidence`` is null for scanner leads, ``fix`` when the fixer never handled it.

    Raises:
        AppError: RUN_NOT_FOUND; FINDING_NOT_FOUND when the run has no finding with this ``seq``.
    """
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        found = await get_finding_with_evidence(conn, run_id, seq)
    if found is None:
        raise AppError(ErrorCode.FINDING_NOT_FOUND, "Finding not found", {"run_id": str(run_id), "seq": seq})
    finding, evidence, fix = found
    return FindingDetail(
        **finding.model_dump(),
        evidence=FindingEvidenceOut.model_validate(evidence) if evidence else None,
        fix=FindingFixOut.model_validate(fix) if fix else None,
    )
