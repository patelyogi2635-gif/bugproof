from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    Uuid,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.agent.model import FixStatus
from app.agent.repository import finding_fixes
from app.core.db import metadata
from app.core.errors import AppError, ErrorCode
from app.publish.model import PublicationRecord, PublicationStatus
from app.runs.model import FindingStatus, RunRecord
from app.runs.repository import CLEARED_LEASE, LEASE_INVARIANT_SQL, findings, interval_s, runs, sql_in_list

publications = Table(
    "publications",
    metadata,
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True),
    Column("status", Text, nullable=False, server_default=PublicationStatus.QUEUED.value),
    Column("repo_full_name", Text, nullable=False),
    Column("branch", Text, nullable=False),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("lease_token", Uuid),
    Column("lease_owner", Text),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("base_branch", Text),
    Column("commit_sha", String(40)),
    Column("pr_number", Integer),
    Column("pr_url", Text),
    Column("error_code", Text),
    Column("error_message", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(f"status IN ({sql_in_list([s.value for s in PublicationStatus])})", name="status_valid"),
    CheckConstraint(LEASE_INVARIANT_SQL, name="lease_matches_status"),
    CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    CheckConstraint("commit_sha IS NULL OR commit_sha ~ '^[0-9a-f]{40}$'", name="commit_sha_hex"),
    CheckConstraint("pr_number IS NULL OR pr_number >= 1", name="pr_number_positive"),
    CheckConstraint("branch LIKE 'bugproof/%'", name="branch_prefix"),
    Index("ix_publications_claimable", "next_attempt_at", "created_at", postgresql_where=text("status = 'queued'")),
    Index("ix_publications_lease_expiry", "lease_expires_at", postgresql_where=text("status = 'running'")),
)


def to_publication(row: Any) -> PublicationRecord:
    """Build a publication record from a result row.

    Args:
        row: Row mapping with every ``publications`` column.

    Returns:
        The record.
    """
    return PublicationRecord.model_validate(dict(row))


async def lock_run(conn: AsyncConnection, run_id: UUID) -> RunRecord | None:
    """Lock a run row for this transaction, so concurrent approvals of one run take turns.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.

    Returns:
        The run, or None when it does not exist.
    """
    row = (await conn.execute(select(runs).where(runs.c.id == run_id).with_for_update())).mappings().first()
    return RunRecord.model_validate(dict(row)) if row else None


async def get_publication(conn: AsyncConnection, run_id: UUID) -> PublicationRecord | None:
    """Load a run's publication.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        The publication, or None before the first approval.
    """
    row = (await conn.execute(select(publications).where(publications.c.run_id == run_id))).mappings().first()
    return to_publication(row) if row else None


async def queue_publication(conn: AsyncConnection, run_id: UUID, repo_full_name: str, branch: str) -> PublicationRecord:
    """Create a run's publish job, or queue it again after a failed attempt (one row per run).

    A queued-again job keeps its ``created_at`` (the commit date), its branch, commit and pull request, so a retry
    rebuilds the same commit and reuses what an earlier attempt already made.

    Args:
        conn: Connection inside an open transaction, holding the run's row lock.
        run_id: Run ID.
        repo_full_name: ``owner/name`` of the target repository.
        branch: ``bugproof/<run-id>``.

    Returns:
        The queued publication, or the existing one when it is not ``failed``.

    Raises:
        AppError: INTERNAL_ERROR when the row disappears inside the run's lock (a programming error).
    """
    statement = pg_insert(publications).values(run_id=run_id, repo_full_name=repo_full_name, branch=branch)
    statement = statement.on_conflict_do_update(
        index_elements=[publications.c.run_id],
        set_={
            "status": PublicationStatus.QUEUED.value,
            "attempts": 0,
            "next_attempt_at": func.now(),
            "error_code": None,
            "error_message": None,
            "finished_at": None,
            "updated_at": func.now(),
            **CLEARED_LEASE,
        },
        where=publications.c.status == PublicationStatus.FAILED.value,
    ).returning(publications)
    row = (await conn.execute(statement)).mappings().first()
    if row is not None:
        return to_publication(row)
    current = await get_publication(conn, run_id)
    if current is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "Publication could not be queued", {"run_id": str(run_id)})
    return current


def fenced_publication(run_id: UUID, lease_token: UUID) -> tuple[Any, ...]:
    """Build the WHERE clause that only matches a publication still held under this exact lease.

    Args:
        run_id: Run ID.
        lease_token: Token handed out by the claim.

    Returns:
        Conditions for ``update(publications).where(...)``.
    """
    return (
        publications.c.run_id == run_id,
        publications.c.lease_token == lease_token,
        publications.c.status == PublicationStatus.RUNNING.value,
    )


async def claim_next_publication(conn: AsyncConnection, worker_id: str, lease_s: float) -> PublicationRecord | None:
    """Claim the oldest due publish job and lease it to this worker (``FOR UPDATE SKIP LOCKED``, as for runs).

    Args:
        conn: Connection inside an open transaction.
        worker_id: Name of the claiming worker.
        lease_s: Lease length from the database's ``now()``.

    Returns:
        The claimed publication, now ``running``, or None when none is due.
    """
    candidate = (
        select(publications.c.run_id)
        .where(
            publications.c.status == PublicationStatus.QUEUED.value,
            publications.c.next_attempt_at <= func.now(),
        )
        .order_by(publications.c.next_attempt_at, publications.c.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    statement = (
        update(publications)
        .where(publications.c.run_id == candidate, publications.c.status == PublicationStatus.QUEUED.value)
        .values(
            status=PublicationStatus.RUNNING.value,
            attempts=publications.c.attempts + 1,
            lease_token=uuid4(),
            lease_owner=worker_id,
            lease_expires_at=func.now() + interval_s(lease_s),
            updated_at=func.now(),
            error_code=None,
            error_message=None,
        )
        .returning(publications)
    )
    row = (await conn.execute(statement)).mappings().first()
    return to_publication(row) if row else None


async def extend_publication_lease(conn: AsyncConnection, run_id: UUID, lease_token: UUID, lease_s: float) -> bool:
    """Renew a publication lease (the heartbeat).

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        lease_s: New lease length from the database's ``now()``.

    Returns:
        False when the lease is no longer ours (the job must stop).
    """
    statement = (
        update(publications)
        .where(*fenced_publication(run_id, lease_token))
        .values(lease_expires_at=func.now() + interval_s(lease_s))
        .returning(publications.c.run_id)
    )
    return (await conn.execute(statement)).scalar_one_or_none() is not None


async def save_publication_progress(
    conn: AsyncConnection, run_id: UUID, lease_token: UUID, values: dict[str, Any]
) -> bool:
    """Store a publish checkpoint (base branch, commit, pull request), only while the lease is ours.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        values: Columns to set, from ``base_branch``, ``commit_sha``, ``pr_number``, ``pr_url``.

    Returns:
        False when the lease is no longer ours.
    """
    statement = (
        update(publications)
        .where(*fenced_publication(run_id, lease_token))
        .values(**values, updated_at=func.now())
        .returning(publications.c.run_id)
    )
    return (await conn.execute(statement)).scalar_one_or_none() is not None


async def finish_publication(
    conn: AsyncConnection,
    run_id: UUID,
    lease_token: UUID,
    status: PublicationStatus,
    error_code: str | None = None,
    error_message: str | None = None,
) -> PublicationRecord | None:
    """Mark a leased publication ``done`` or ``failed`` and release its lease.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        status: ``done`` or ``failed``.
        error_code: Error code for ``failed``.
        error_message: Client-safe message for ``failed``.

    Returns:
        The finished publication, or None when the lease is no longer ours.

    Raises:
        ValueError: For another status (a programming error).
    """
    if status not in {PublicationStatus.DONE, PublicationStatus.FAILED}:
        raise ValueError("a publication finishes as done or failed")
    statement = (
        update(publications)
        .where(*fenced_publication(run_id, lease_token))
        .values(
            status=status.value,
            error_code=error_code,
            error_message=error_message,
            finished_at=func.now(),
            updated_at=func.now(),
            **CLEARED_LEASE,
        )
        .returning(publications)
    )
    row = (await conn.execute(statement)).mappings().first()
    return to_publication(row) if row else None


async def requeue_publication(
    conn: AsyncConnection, run_id: UUID, lease_token: UUID, delay_s: float, count_attempt: bool
) -> PublicationRecord | None:
    """Put a leased publication back in the queue, due after ``delay_s``, and release its lease.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        lease_token: Token from the claim.
        delay_s: Seconds until it may be claimed again.
        count_attempt: False after a graceful shutdown, so the attempt is given back.

    Returns:
        The queued publication, or None when the lease is no longer ours.
    """
    statement = (
        update(publications)
        .where(*fenced_publication(run_id, lease_token))
        .values(
            status=PublicationStatus.QUEUED.value,
            attempts=publications.c.attempts if count_attempt else func.greatest(publications.c.attempts - 1, 0),
            next_attempt_at=func.now() + interval_s(delay_s),
            updated_at=func.now(),
            **CLEARED_LEASE,
        )
        .returning(publications)
    )
    row = (await conn.execute(statement)).mappings().first()
    return to_publication(row) if row else None


async def lock_expired_publications(conn: AsyncConnection, limit: int) -> list[PublicationRecord]:
    """Lock running publications whose lease expired, skipping rows other sweepers hold.

    Args:
        conn: Connection inside an open transaction.
        limit: Maximum rows.

    Returns:
        Expired publications, oldest expiry first.
    """
    query = (
        select(publications)
        .where(
            publications.c.status == PublicationStatus.RUNNING.value,
            publications.c.lease_expires_at < func.now(),
        )
        .order_by(publications.c.lease_expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return [to_publication(row) for row in (await conn.execute(query)).mappings().all()]


async def count_fixed(conn: AsyncConnection, run_id: UUID) -> int:
    """Count a run's findings with an accepted fix, to decide whether it waits for approval.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        Number of ``fixed`` findings whose fix row is ``fixed``.
    """
    query = (
        select(func.count())
        .select_from(findings.join(finding_fixes, finding_fixes.c.finding_id == findings.c.id))
        .where(
            findings.c.run_id == run_id,
            findings.c.status == FindingStatus.FIXED.value,
            finding_fixes.c.status == FixStatus.FIXED.value,
        )
    )
    return (await conn.execute(query)).scalar_one()
