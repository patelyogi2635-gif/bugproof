from uuid import UUID

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Table, Text, Uuid, func, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.db import metadata
from app.sandbox.model import BaselineStatus, SandboxReport, StoredBaseline

COUNTS_NON_NEGATIVE_SQL = "total >= 0 AND passed >= 0 AND failed >= 0 AND errors >= 0 AND skipped >= 0"
STATUS_LIST_SQL = ", ".join(f"'{status.value}'" for status in BaselineStatus)

run_baselines = Table(
    "run_baselines",
    metadata,
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True),
    Column("commit_sha", String(40), nullable=False),
    Column("status", Text, nullable=False),
    Column("python", Text),
    Column("image_id", Text, nullable=False),
    Column("total", Integer, nullable=False),
    Column("passed", Integer, nullable=False),
    Column("failed", Integer, nullable=False),
    Column("errors", Integer, nullable=False),
    Column("skipped", Integer, nullable=False),
    Column("report", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(f"status IN ({STATUS_LIST_SQL})", name="status_valid"),
    CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_sha_hex"),
    CheckConstraint(COUNTS_NON_NEGATIVE_SQL, name="counts_non_negative"),
)


async def upsert_baseline(conn: AsyncConnection, run_id: UUID, commit_sha: str, report: SandboxReport) -> None:
    """Store a run's baseline, replacing any earlier copy (writes are at-least-once).

    Call it in the same transaction as the fenced ``complete_run``, after that call succeeded, so only the worker
    that still holds the lease can store a baseline.

    Args:
        conn: Connection inside an open transaction.
        run_id: Run ID.
        commit_sha: Commit the baseline was taken on.
        report: Baseline report, already trimmed for storage.
    """
    values = {
        "commit_sha": commit_sha,
        "status": report.status.value,
        "python": report.python,
        "image_id": report.image_id,
        "total": report.total,
        "passed": report.passed,
        "failed": report.failed,
        "errors": report.errors,
        "skipped": report.skipped,
        "report": report.model_dump(mode="json"),
    }
    statement = (
        insert(run_baselines)
        .values(run_id=run_id, **values)
        .on_conflict_do_update(index_elements=[run_baselines.c.run_id], set_={**values, "updated_at": func.now()})
    )
    await conn.execute(statement)


async def get_baseline(conn: AsyncConnection, run_id: UUID) -> StoredBaseline | None:
    """Load a run's stored baseline.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        The baseline, or None when the run has none.
    """
    query = select(
        run_baselines.c.run_id,
        run_baselines.c.commit_sha,
        run_baselines.c.report,
        run_baselines.c.created_at,
        run_baselines.c.updated_at,
    ).where(run_baselines.c.run_id == run_id)
    row = (await conn.execute(query)).mappings().first()
    return StoredBaseline.model_validate(dict(row)) if row else None
