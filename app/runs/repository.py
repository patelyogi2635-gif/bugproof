from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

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
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.db import metadata
from app.core.errors import AppError, ErrorCode
from app.runs.model import (
    REUSABLE_STATUSES,
    TERMINAL_STATUSES,
    EventType,
    FindingStatus,
    RunEvent,
    RunRecord,
    RunStatus,
)

RUN_LOCK_PREFIX = "run:"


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
    CheckConstraint(f"status IN ({sql_in_list([s.value for s in RunStatus])})", name="status_valid"),
    CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_sha_hex"),
    CheckConstraint("event_seq >= 0", name="event_seq_non_negative"),
    Index("ix_runs_created_at_id", "created_at", "id"),
    Index("ix_runs_repo_sha_created_at", "repo_full_name", "commit_sha", "created_at"),
    Index("ix_runs_active_status", "status", postgresql_where=text("status IN ('queued', 'running')")),
)

findings = Table(
    "findings",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False),
    Column("source", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=FindingStatus.UNVERIFIED.value),
    Column("file_path", Text, nullable=False),
    Column("line", Integer),
    Column("title", Text, nullable=False),
    Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(f"status IN ({sql_in_list([s.value for s in FindingStatus])})", name="status_valid"),
    CheckConstraint("line IS NULL OR line >= 1", name="line_positive"),
    Index("ix_findings_run_id", "run_id"),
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


def run_lock_key(repo_full_name: str, commit_sha: str) -> str:
    """Build the advisory-lock key that serializes run creation for one repository commit.

    Args:
        repo_full_name: ``owner/name``.
        commit_sha: Pinned commit SHA.

    Returns:
        Case-insensitive key such as ``run:pallets/itsdangerous@672971d...``.
    """
    return f"{RUN_LOCK_PREFIX}{repo_full_name.lower()}@{commit_sha.lower()}"


async def lock_run_key(conn: AsyncConnection, key: str) -> None:
    """Take a transaction-scoped advisory lock; it is released automatically at commit or rollback.

    Concurrent transactions with the same key wait here; other keys are not blocked.

    Args:
        conn: Connection inside an open transaction.
        key: Lock key from ``run_lock_key``.
    """
    await conn.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def find_reusable_run(
    conn: AsyncConnection, repo_full_name: str, commit_sha: str, window_s: int
) -> RunRecord | None:
    """Find the newest run of the same commit that a new request may reuse instead of starting another.

    Failed runs never count, so retrying after a failure starts a fresh run.

    Args:
        conn: Connection inside an open transaction, holding the advisory lock for this key.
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
    conn: AsyncConnection, run_id: UUID, repo_full_name: str, repo_url: str, ref: str, commit_sha: str
) -> RunRecord:
    """Insert a new run in the ``queued`` state.

    Args:
        conn: Connection inside an open transaction.
        run_id: New run ID.
        repo_full_name: ``owner/name``.
        repo_url: Canonical repository URL.
        ref: Ref the user asked for (branch, tag or SHA), after resolution.
        commit_sha: Pinned commit SHA (40 lowercase hex characters).

    Returns:
        The stored run.
    """
    statement = (
        insert(runs)
        .values(id=run_id, repo_full_name=repo_full_name, repo_url=repo_url, ref=ref, commit_sha=commit_sha)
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
) -> list[RunRecord]:
    """List runs newest first with keyset pagination.

    Args:
        conn: Open connection.
        limit: Maximum rows to return. Pass ``page_size + 1`` to learn whether another page exists.
        after: ``(created_at, id)`` of the last row of the previous page, or None for the first page.
        status: Only runs in this state, when given.

    Returns:
        Runs ordered by ``created_at`` then ``id``, both descending.
    """
    query = select(runs).order_by(runs.c.created_at.desc(), runs.c.id.desc()).limit(limit)
    if after is not None:
        query = query.where(tuple_(runs.c.created_at, runs.c.id) < tuple_(*after))
    if status is not None:
        query = query.where(runs.c.status == status.value)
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

    The check and the write are one UPDATE, so two concurrent callers can never both succeed.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        to: Target state.
        allowed_from: States the run may be in for the move to happen.
        error_code: Error code to store, for a move to ``failed``.
        error_message: Client-safe error message to store.

    Returns:
        The updated run, or None when the run does not exist or is in a state outside ``allowed_from``.
    """
    values: dict[str, Any] = {
        "status": to.value,
        "updated_at": func.now(),
        "error_code": error_code,
        "error_message": error_message,
    }
    if to == RunStatus.RUNNING:
        values["started_at"] = func.now()
    if to in TERMINAL_STATUSES:
        values["finished_at"] = func.now()
    statement = (
        update(runs)
        .where(runs.c.id == run_id, runs.c.status.in_([status.value for status in allowed_from]))
        .values(**values)
        .returning(runs)
    )
    row = (await conn.execute(statement)).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def append_event(
    conn: AsyncConnection, run_id: UUID, event_type: EventType, data: dict[str, Any] | None = None
) -> RunEvent:
    """Append an event with the next per-run sequence number.

    Bumping ``runs.event_seq`` locks the run row until the transaction ends, so events of one run get
    gap-free numbers in commit order. Call it in the same transaction as the change the event describes.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        event_type: Kind of event.
        data: Small JSON payload. Never put secrets, prompts or repository code here.

    Returns:
        The stored event.

    Raises:
        AppError: RUN_NOT_FOUND when the run does not exist.
    """
    bump = update(runs).where(runs.c.id == run_id).values(event_seq=runs.c.event_seq + 1).returning(runs.c.event_seq)
    seq = (await conn.execute(bump)).scalar_one_or_none()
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
