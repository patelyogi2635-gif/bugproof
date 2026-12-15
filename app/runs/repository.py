from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Interval,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    insert,
    literal,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.repository import users
from app.core.db import metadata
from app.core.errors import AppError, ErrorCode
from app.runs.model import (
    REUSABLE_STATUSES,
    TERMINAL_STATUSES,
    EventType,
    FindingOut,
    FindingSource,
    FindingStatus,
    RunEvent,
    RunRecord,
    RunStatus,
)
from app.scanners.model import ScanReport, ScanTool, Severity

RUN_LOCK_PREFIX = "run-create:user:"
GLOBAL_RUN_LOCK_KEY = "run-create:global"
CLEARED_LEASE: dict[str, None] = {"lease_token": None, "lease_owner": None, "lease_expires_at": None}
LEASE_INVARIANT_SQL = (
    "(status = 'running') = (lease_token IS NOT NULL AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)"
)


def sql_in_list(values: list[str]) -> str:
    """Render a list of trusted enum values as a SQL ``IN`` list for a CHECK constraint.

    Args:
        values: Enum values defined in code, never user input.

    Returns:
        For example ``'queued', 'running'``.
    """
    return ", ".join(f"'{value}'" for value in values)


runs = Table(
    "runs",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("repo_full_name", Text, nullable=False),
    Column("repo_url", Text, nullable=False),
    Column("ref", Text, nullable=False),
    Column("commit_sha", String(40), nullable=False),
    Column("status", Text, nullable=False, server_default=RunStatus.QUEUED.value),
    Column("error_code", Text),
    Column("error_message", Text),
    Column("event_seq", Integer, nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("lease_token", Uuid),
    Column("lease_owner", Text),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("map_schema_version", Integer),
    Column("map_config_hash", Text),
    Column("scan_summary", JSONB),
    Column("agent_summary", JSONB),
    Column("owner_id", Uuid, ForeignKey(users.c.id, ondelete="SET NULL")),
    CheckConstraint(f"status IN ({sql_in_list([s.value for s in RunStatus])})", name="status_valid"),
    CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_sha_hex"),
    CheckConstraint("event_seq >= 0", name="event_seq_non_negative"),
    CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    CheckConstraint(LEASE_INVARIANT_SQL, name="lease_matches_status"),
    Index("ix_runs_created_at_id", "created_at", "id"),
    Index("ix_runs_repo_sha_created_at", "repo_full_name", "commit_sha", "created_at"),
    Index("ix_runs_active_status", "status", postgresql_where=text("status IN ('queued', 'running')")),
    Index("ix_runs_claimable", "next_attempt_at", "created_at", postgresql_where=text("status = 'queued'")),
    Index("ix_runs_lease_expiry", "lease_expires_at", postgresql_where=text("status = 'running'")),
    Index("ix_runs_owner_created_at", "owner_id", "created_at"),
)

findings = Table(
    "findings",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("source", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=FindingStatus.UNVERIFIED.value),
    Column("tool", Text),
    Column("rule_id", Text),
    Column("severity", Text, nullable=False),
    Column("file_path", Text, nullable=False),
    Column("line", Integer),
    Column("title", Text, nullable=False),
    Column("fingerprint", Text),
    Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(f"status IN ({sql_in_list([s.value for s in FindingStatus])})", name="status_valid"),
    CheckConstraint("line IS NULL OR line >= 1", name="line_positive"),
    CheckConstraint(f"severity IN ({sql_in_list([s.value for s in Severity])})", name="severity_valid"),
    CheckConstraint("seq >= 1", name="seq_positive"),
    UniqueConstraint("run_id", "seq"),
    UniqueConstraint("run_id", "fingerprint"),
)

events = Table(
    "events",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("type", Text, nullable=False),
    Column("data", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("seq >= 1", name="seq_positive"),
    UniqueConstraint("run_id", "seq"),
)


def run_lock_key(owner_id: UUID) -> str:
    """Build the advisory-lock key that serializes run creation for one user.

    Reuse and the daily quota are both per user, so one lock per user makes both checks race-free.

    Args:
        owner_id: User who starts the run.

    Returns:
        Key such as ``run-create:user:<uuid>``.
    """
    return f"{RUN_LOCK_PREFIX}{owner_id}"


async def lock_run_key(conn: AsyncConnection, key: str) -> None:
    """Take a transaction-scoped advisory lock; it is released automatically at commit or rollback.

    Concurrent transactions with the same key wait here; other keys are not blocked.

    Args:
        conn: Connection inside an open transaction.
        key: Lock key from ``run_lock_key``.
    """
    await conn.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def find_reusable_run(
    conn: AsyncConnection, owner_id: UUID, repo_full_name: str, commit_sha: str, window_s: int
) -> RunRecord | None:
    """Find the user's newest run of the same commit that a new request may reuse instead of starting another.

    Failed runs never count, so retrying after a failure starts a fresh run. Runs of other users never count,
    because a user may only see their own runs.

    Args:
        conn: Connection inside an open transaction, holding the user's advisory lock.
        owner_id: User who asks for the run.
        repo_full_name: ``owner/name`` as returned by GitHub.
        commit_sha: Pinned commit SHA.
        window_s: Only runs created within this many seconds count; 0 disables reuse.

    Returns:
        The reusable run, or None.
    """
    if window_s <= 0:
        return None
    query = (
        select(runs)
        .where(
            runs.c.owner_id == owner_id,
            runs.c.repo_full_name == repo_full_name,
            runs.c.commit_sha == commit_sha,
            runs.c.status.in_([status.value for status in REUSABLE_STATUSES]),
            runs.c.created_at > func.now() - literal(timedelta(seconds=window_s), Interval),
        )
        .order_by(runs.c.created_at.desc(), runs.c.id.desc())
        .limit(1)
    )
    row = (await conn.execute(query)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def insert_run(
    conn: AsyncConnection,
    run_id: UUID,
    repo_full_name: str,
    repo_url: str,
    ref: str,
    commit_sha: str,
    owner_id: UUID | None = None,
) -> RunRecord:
    """Insert a new run in the ``queued`` state.

    Args:
        conn: Connection inside an open transaction.
        run_id: New run ID.
        repo_full_name: ``owner/name``.
        repo_url: Canonical repository URL.
        ref: Ref the user asked for (branch, tag or SHA), after resolution.
        commit_sha: Pinned commit SHA (40 lowercase hex characters).
        owner_id: User who started the run; None for runs without an owner (evals), which only admins see.

    Returns:
        The stored run.
    """
    statement = (
        insert(runs)
        .values(
            id=run_id,
            repo_full_name=repo_full_name,
            repo_url=repo_url,
            ref=ref,
            commit_sha=commit_sha,
            owner_id=owner_id,
        )
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().one()
    return RunRecord.model_validate(dict(row))


async def get_run(conn: AsyncConnection, run_id: UUID) -> RunRecord | None:
    """Load one run.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        The run, or None when it does not exist.
    """
    row = (await conn.execute(select(runs).where(runs.c.id == run_id))).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def list_runs_page(
    conn: AsyncConnection,
    limit: int,
    after: tuple[datetime, UUID] | None = None,
    status: RunStatus | None = None,
    owner_id: UUID | None = None,
) -> list[RunRecord]:
    """List runs newest first with keyset pagination.

    Args:
        conn: Open connection.
        limit: Maximum rows to return. Pass ``page_size + 1`` to learn whether another page exists.
        after: ``(created_at, id)`` of the last row of the previous page, or None for the first page.
        status: Only runs in this state, when given.
        owner_id: Only this user's runs, when given (every run otherwise, for admins).

    Returns:
        Runs ordered by ``created_at`` then ``id``, both descending.
    """
    query = select(runs).order_by(runs.c.created_at.desc(), runs.c.id.desc()).limit(limit)
    if after is not None:
        query = query.where(tuple_(runs.c.created_at, runs.c.id) < tuple_(*after))
    if status is not None:
        query = query.where(runs.c.status == status.value)
    if owner_id is not None:
        query = query.where(runs.c.owner_id == owner_id)
    rows = (await conn.execute(query)).mappings().all()
    return [RunRecord.model_validate(dict(row)) for row in rows]


async def transition_status(
    conn: AsyncConnection,
    run_id: UUID,
    to: RunStatus,
    allowed_from: frozenset[RunStatus],
    error_code: str | None = None,
    error_message: str | None = None,
) -> RunRecord | None:
    """Move a run to a new state only if it is still in one of the allowed states (compare-and-set).

    The check and the write are one UPDATE, so two concurrent callers can never both succeed. This path never
    starts a run (only ``claim_next_run`` does, because a running run must hold a lease), and it clears any lease,
    so a worker still holding one is fenced out on its next write. A terminal move keeps an earlier ``finished_at``
    (the end of the analysis), so publishing or rejecting later does not rewrite it.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        to: Target state; never ``running``.
        allowed_from: States the run may be in for the move to happen.
        error_code: Error code to store, for a move to ``failed``.
        error_message: Client-safe error message to store.

    Returns:
        The updated run, or None when the run does not exist or is in a state outside ``allowed_from``.

    Raises:
        ValueError: When ``to`` is ``running`` (a programming error).
    """
    if to == RunStatus.RUNNING:
        raise ValueError("runs start only through claim_next_run")
    values: dict[str, Any] = {
        "status": to.value,
        "updated_at": func.now(),
        "error_code": error_code,
        "error_message": error_message,
        **CLEARED_LEASE,
    }
    if to in TERMINAL_STATUSES:
        values["finished_at"] = func.coalesce(runs.c.finished_at, func.now())
    statement = (
        update(runs)
        .where(runs.c.id == run_id, runs.c.status.in_([status.value for status in allowed_from]))
        .values(**values)
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def append_event(
    conn: AsyncConnection,
    run_id: UUID,
    event_type: EventType,
    data: dict[str, Any] | None = None,
    lease_token: UUID | None = None,
) -> RunEvent:
    """Append an event with the next per-run sequence number.

    Bumping ``runs.event_seq`` locks the run row until the transaction ends, so events of one run get
    gap-free numbers in commit order. Call it in the same transaction as the change the event describes.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        event_type: Kind of event.
        data: Small JSON payload. Never put secrets, prompts or repository code here.
        lease_token: When given, the event is written only while the run is still leased with this token, so a
            worker that lost its lease cannot add progress events to a run it no longer owns.

    Returns:
        The stored event.

    Raises:
        AppError: RUN_NOT_FOUND when the run does not exist; LEASE_LOST when ``lease_token`` no longer holds it.
    """
    match = fenced(run_id, lease_token) if lease_token is not None else (runs.c.id == run_id,)
    bump = update(runs).where(*match).values(event_seq=runs.c.event_seq + 1).returning(runs.c.event_seq)
    seq = (await conn.execute(bump)).scalar_one_or_none()
    if seq is None and lease_token is not None:
        raise AppError(ErrorCode.LEASE_LOST, "Run lease lost", {"run_id": str(run_id)})
    if seq is None:
        raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
    statement = (
        insert(events)
        .values(run_id=run_id, seq=seq, type=event_type.value, data=data or {})
        .returning(events.c.run_id, events.c.seq, events.c.type, events.c.data, events.c.created_at)
    )
    row = (await conn.execute(statement)).mappings().one()
    return RunEvent.model_validate(dict(row))


async def list_events(conn: AsyncConnection, run_id: UUID, after_seq: int, limit: int) -> list[RunEvent]:
    """List events of one run after a sequence number, oldest first (the SSE replay query).

    Args:
        conn: Open connection.
        run_id: Run ID.
        after_seq: Return only events with a larger ``seq``; 0 for all.
        limit: Maximum events to return.

    Returns:
        Events ordered by ``seq``.
    """
    query = (
        select(events.c.run_id, events.c.seq, events.c.type, events.c.data, events.c.created_at)
        .where(events.c.run_id == run_id, events.c.seq > after_seq)
        .order_by(events.c.seq)
        .limit(limit)
    )
    rows = (await conn.execute(query)).mappings().all()
    return [RunEvent.model_validate(dict(row)) for row in rows]


def interval_s(seconds: float) -> Any:
    """Build a SQL interval bound parameter, to add to ``now()`` on the database clock.

    Args:
        seconds: Length in seconds.

    Returns:
        A bound INTERVAL expression.
    """
    return literal(timedelta(seconds=seconds), Interval)


def fenced(run_id: UUID, lease_token: UUID) -> tuple[Any, ...]:
    """Build the WHERE clause that only matches a run still held under this exact lease.

    Args:
        run_id: Run ID.
        lease_token: Token handed out by the claim.

    Returns:
        Conditions for ``update(runs).where(...)``.
    """
    return (runs.c.id == run_id, runs.c.lease_token == lease_token, runs.c.status == RunStatus.RUNNING.value)


async def hold_run_lease(conn: AsyncConnection, run_id: UUID, lease_token: UUID) -> None:
    """Lock the run row for this transaction, only while our lease still holds it.

    Every mid-run checkpoint starts with this, so a worker that lost its lease writes nothing, and concurrent
    checkpoints of one run (parallel verdicts) take turns, which keeps ``seq`` allocation safe.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.

    Raises:
        AppError: LEASE_LOST when the lease moved on.
    """
    statement = update(runs).where(*fenced(run_id, lease_token)).values(updated_at=func.now()).returning(runs.c.id)
    if (await conn.execute(statement)).scalar_one_or_none() is None:
        raise AppError(ErrorCode.LEASE_LOST, "Run lease lost", {"run_id": str(run_id)})


async def claim_next_run(conn: AsyncConnection, worker_id: str, lease_s: float) -> RunRecord | None:
    """Claim the oldest due queued run and lease it to this worker.

    ``FOR UPDATE SKIP LOCKED`` lets many workers run this at once: each locks a different row and skips the rows
    other claimers hold, so a run is never claimed twice and no claimer waits. Every claim gets a new lease token
    (the fencing token) and counts as one attempt.

    Args:
        conn: Connection inside an open transaction.
        worker_id: Name of the claiming worker, stored for debugging.
        lease_s: Lease length; the lease ends at the database's ``now() + lease_s``.

    Returns:
        The claimed run, now ``running``, or None when no run is due.
    """
    candidate = (
        select(runs.c.id)
        .where(runs.c.status == RunStatus.QUEUED.value, runs.c.next_attempt_at <= func.now())
        .order_by(runs.c.next_attempt_at, runs.c.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    statement = (
        update(runs)
        .where(runs.c.id == candidate, runs.c.status == RunStatus.QUEUED.value)
        .values(
            status=RunStatus.RUNNING.value,
            attempts=runs.c.attempts + 1,
            lease_token=uuid4(),
            lease_owner=worker_id,
            lease_expires_at=func.now() + interval_s(lease_s),
            started_at=func.coalesce(runs.c.started_at, func.now()),
            updated_at=func.now(),
            error_code=None,
            error_message=None,
        )
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def extend_lease(conn: AsyncConnection, run_id: UUID, lease_token: UUID, lease_s: float) -> datetime | None:
    """Renew a lease (the heartbeat).

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        lease_s: New lease length from the database's ``now()``.

    Returns:
        The new expiry time, or None when the lease is no longer ours (the job must stop).
    """
    statement = (
        update(runs)
        .where(*fenced(run_id, lease_token))
        .values(lease_expires_at=func.now() + interval_s(lease_s))
        .returning(runs.c.lease_expires_at)
    )
    return (await conn.execute(statement)).scalar_one_or_none()


async def complete_run(
    conn: AsyncConnection,
    run_id: UUID,
    lease_token: UUID,
    map_schema_version: int,
    map_config_hash: str,
    status: RunStatus = RunStatus.DONE,
) -> RunRecord | None:
    """Mark a leased run as finished (``done``, or ``awaiting_approval`` when it has fixes to publish) and release
    its lease.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        map_schema_version: Schema version of the stored repo map.
        map_config_hash: Config hash of the stored repo map.
        status: ``done`` or ``awaiting_approval``.

    Returns:
        The finished run, or None when the lease is no longer ours.

    Raises:
        ValueError: For another status (a programming error).
    """
    if status not in {RunStatus.DONE, RunStatus.AWAITING_APPROVAL}:
        raise ValueError("a run completes as done or awaiting_approval")
    statement = (
        update(runs)
        .where(*fenced(run_id, lease_token))
        .values(
            status=status.value,
            map_schema_version=map_schema_version,
            map_config_hash=map_config_hash,
            finished_at=func.now(),
            updated_at=func.now(),
            **CLEARED_LEASE,
        )
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def fail_run(
    conn: AsyncConnection, run_id: UUID, lease_token: UUID, error_code: str, error_message: str
) -> RunRecord | None:
    """Mark a leased run ``failed`` and release its lease.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        error_code: Error code to store.
        error_message: Client-safe message to store.

    Returns:
        The failed run, or None when the lease is no longer ours.
    """
    statement = (
        update(runs)
        .where(*fenced(run_id, lease_token))
        .values(
            status=RunStatus.FAILED.value,
            error_code=error_code,
            error_message=error_message,
            finished_at=func.now(),
            updated_at=func.now(),
            **CLEARED_LEASE,
        )
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def requeue_run(
    conn: AsyncConnection, run_id: UUID, lease_token: UUID, delay_s: float, count_attempt: bool
) -> RunRecord | None:
    """Put a leased run back in the queue, due after ``delay_s``, and release its lease.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        delay_s: Seconds from the database's ``now()`` until the run may be claimed again.
        count_attempt: False when the attempt was cut short by a graceful shutdown and must not use up a retry.

    Returns:
        The queued run, or None when the lease is no longer ours.
    """
    statement = (
        update(runs)
        .where(*fenced(run_id, lease_token))
        .values(
            status=RunStatus.QUEUED.value,
            attempts=runs.c.attempts if count_attempt else func.greatest(runs.c.attempts - 1, 0),
            next_attempt_at=func.now() + interval_s(delay_s),
            updated_at=func.now(),
            **CLEARED_LEASE,
        )
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def lock_expired_runs(conn: AsyncConnection, limit: int) -> list[RunRecord]:
    """Lock running runs whose lease has expired on the database clock, skipping rows other sweepers hold.

    Args:
        conn: Connection inside an open transaction; the locks last until it ends.
        limit: Maximum rows to lock.

    Returns:
        The expired runs, oldest expiry first. Release each with ``requeue_run`` or ``fail_run`` using its own
        ``lease_token`` in the same transaction.
    """
    query = (
        select(runs)
        .where(runs.c.status == RunStatus.RUNNING.value, runs.c.lease_expires_at < func.now())
        .order_by(runs.c.lease_expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    rows = (await conn.execute(query)).mappings().all()
    return [RunRecord.model_validate(dict(row)) for row in rows]


async def count_queued(conn: AsyncConnection) -> int:
    """Count runs waiting in the queue.

    Args:
        conn: Open connection.

    Returns:
        Number of ``queued`` runs.
    """
    query = select(func.count()).select_from(runs).where(runs.c.status == RunStatus.QUEUED.value)
    return (await conn.execute(query)).scalar_one()


async def count_runs_since(conn: AsyncConnection, since: datetime, owner_id: UUID | None = None) -> int:
    """Count runs created at or after a moment, for the daily quotas.

    Args:
        conn: Open connection.
        since: Start of the counting window (the start of the UTC day).
        owner_id: Only this user's runs, when given; every run otherwise.

    Returns:
        Number of runs.
    """
    query = select(func.count()).select_from(runs).where(runs.c.created_at >= since)
    if owner_id is not None:
        query = query.where(runs.c.owner_id == owner_id)
    return (await conn.execute(query)).scalar_one()


async def get_run_owner(conn: AsyncConnection, run_id: UUID) -> tuple[bool, UUID | None]:
    """Look up who owns a run.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        ``(exists, owner_id)``; ``owner_id`` is None for a run without an owner.
    """
    row = (await conn.execute(select(runs.c.owner_id).where(runs.c.id == run_id))).first()
    return (False, None) if row is None else (True, row.owner_id)


async def get_run_statuses(conn: AsyncConnection, run_ids: list[UUID]) -> dict[UUID, RunRecord]:
    """Load several runs at once, for workspace cleanup.

    Args:
        conn: Open connection.
        run_ids: Run IDs.

    Returns:
        Runs by ID; unknown IDs are missing from the result.
    """
    if not run_ids:
        return {}
    rows = (await conn.execute(select(runs).where(runs.c.id.in_(run_ids)))).mappings().all()
    return {row["id"]: RunRecord.model_validate(dict(row)) for row in rows}


async def store_scan(conn: AsyncConnection, run_id: UUID, report: ScanReport) -> int:
    """Store a run's scan summary and its findings as ``unverified`` scanner findings.

    Call it in the same transaction as the fenced ``complete_run``, after that call succeeded, so only the worker
    that still holds the lease can store findings. Findings get ``seq`` 1..n in the report's order (most severe
    first); a finding whose fingerprint is already stored for the run is skipped.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        report: Scan report, already deduplicated and capped.

    Returns:
        Number of findings inserted.
    """
    summary = report.model_dump(mode="json", exclude={"findings"})
    await conn.execute(update(runs).where(runs.c.id == run_id).values(scan_summary=summary))
    if not report.findings:
        return 0
    rows = [
        {
            "id": uuid4(),
            "run_id": run_id,
            "seq": seq,
            "source": FindingSource.SCANNER.value,
            "status": FindingStatus.UNVERIFIED.value,
            "tool": finding.tool.value,
            "rule_id": finding.rule_id,
            "severity": finding.severity.value,
            "file_path": finding.file_path,
            "line": finding.line,
            "title": finding.title,
            "fingerprint": finding.fingerprint,
            "details": finding.details,
        }
        for seq, finding in enumerate(report.findings, start=1)
    ]
    result = await conn.execute(pg_insert(findings).values(rows).on_conflict_do_nothing())
    return result.rowcount


async def list_findings_page(
    conn: AsyncConnection,
    run_id: UUID,
    limit: int,
    after_seq: int = 0,
    severity: Severity | None = None,
    tool: ScanTool | None = None,
    rule_id: str | None = None,
    source: FindingSource | None = None,
    finding_status: FindingStatus | None = None,
) -> list[FindingOut]:
    """List a run's findings in ``seq`` order (most severe first for scanner findings), keyset-paginated.

    Args:
        conn: Open connection.
        run_id: Run ID.
        limit: Maximum rows. Pass ``page_size + 1`` to learn whether another page exists.
        after_seq: ``seq`` of the last row of the previous page; 0 for the first page.
        severity: Only this severity, when given.
        tool: Only this scanner, when given.
        rule_id: Only this rule, when given.
        source: Only scanner or only agent findings, when given.
        finding_status: Only this status, when given.

    Returns:
        Findings ordered by ``seq``.
    """
    query = (
        select(findings)
        .where(findings.c.run_id == run_id, findings.c.seq > after_seq)
        .order_by(findings.c.seq)
        .limit(limit)
    )
    if severity is not None:
        query = query.where(findings.c.severity == severity.value)
    if tool is not None:
        query = query.where(findings.c.tool == tool.value)
    if rule_id is not None:
        query = query.where(findings.c.rule_id == rule_id)
    if source is not None:
        query = query.where(findings.c.source == source.value)
    if finding_status is not None:
        query = query.where(findings.c.status == finding_status.value)
    rows = (await conn.execute(query)).mappings().all()
    return [FindingOut.model_validate(dict(row)) for row in rows]
