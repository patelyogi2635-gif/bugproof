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
    Table,
    Text,
    Uuid,
    func,
    insert,
    select,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import Settings
from app.core.db import metadata, transaction
from app.llm.controller import new_run_budget
from app.llm.model import CallRecord, CallStatus, Recorder, RunBudget

STATUS_LIST_SQL = ", ".join(f"'{status.value}'" for status in CallStatus)
TOKENS_NON_NEGATIVE_SQL = (
    "estimated_tokens >= 0 AND charged_tokens >= 0 AND latency_ms >= 0 AND attempt >= 0 "
    "AND (prompt_tokens IS NULL OR prompt_tokens >= 0) AND (completion_tokens IS NULL OR completion_tokens >= 0)"
)

llm_calls = Table(
    "llm_calls",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("run_id", Uuid, ForeignKey("runs.id", ondelete="CASCADE")),
    Column("step", Text, nullable=False),
    Column("provider", Text),
    Column("model", Text),
    Column("attempt", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("error_code", Text),
    Column("http_status", Integer),
    Column("prompt_tokens", Integer),
    Column("completion_tokens", Integer),
    Column("estimated_tokens", Integer, nullable=False),
    Column("charged_tokens", Integer, nullable=False),
    Column("latency_ms", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(f"status IN ({STATUS_LIST_SQL})", name="status_valid"),
    CheckConstraint(TOKENS_NON_NEGATIVE_SQL, name="numbers_non_negative"),
    Index("ix_llm_calls_run_id_created_at", "run_id", "created_at"),
)


async def insert_llm_call(conn: AsyncConnection, record: CallRecord) -> None:
    """Store one LLM call record. No prompt or answer text is ever stored.

    Args:
        conn: Connection inside an open transaction.
        record: Call record.
    """
    await conn.execute(insert(llm_calls).values(**record.model_dump(mode="json")))


async def sum_charged_tokens(conn: AsyncConnection, run_id: UUID) -> int:
    """Total tokens a run has been charged so far, over all its attempts.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        Sum of ``charged_tokens``; 0 when the run made no calls.
    """
    query = select(func.coalesce(func.sum(llm_calls.c.charged_tokens), 0)).where(llm_calls.c.run_id == run_id)
    return int((await conn.execute(query)).scalar_one())


def make_db_recorder(engine: AsyncEngine, settings: Settings) -> Recorder:
    """Build a recorder that writes each call record in its own short transaction.

    Args:
        engine: Shared engine.
        settings: Application settings.

    Returns:
        Recorder; it raises AppError DB_UNAVAILABLE on database trouble, which ``record_call`` logs and ignores.
    """

    async def record(call: CallRecord) -> None:
        async with transaction(engine, settings) as conn:
            await insert_llm_call(conn, call)

    return record


async def load_run_budget(engine: AsyncEngine, run_id: UUID, settings: Settings) -> RunBudget:
    """Create a run's budget with the tokens earlier attempts of the same run already spent.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        settings: Application settings.

    Returns:
        The budget.

    Raises:
        AppError: DB_UNAVAILABLE when the database cannot be reached.
    """
    async with transaction(engine, settings) as conn:
        used = await sum_charged_tokens(conn, run_id)
    return new_run_budget(settings, run_id=run_id, used=used)


async def count_answered_calls(conn: AsyncConnection, run_id: UUID) -> int:
    """Count a run's LLM calls that got an answer, so a retried attempt keeps counting toward the call cap.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        Number of ``ok`` call records.
    """
    query = (
        select(func.count())
        .select_from(llm_calls)
        .where(llm_calls.c.run_id == run_id, llm_calls.c.status == CallStatus.OK.value)
    )
    return (await conn.execute(query)).scalar_one()
