from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.llm.model import CallStatus
from app.llm.repository import llm_calls
from app.runs.model import RunStatus
from app.runs.repository import runs

ACTIVE_STATUSES = (RunStatus.QUEUED.value, RunStatus.RUNNING.value)


async def count_active_runs(conn: AsyncConnection) -> int:
    """Count runs a worker could claim or is working on.

    Args:
        conn: Open connection.

    Returns:
        Number of queued or running runs.
    """
    query = select(func.count()).select_from(runs).where(runs.c.status.in_(ACTIVE_STATUSES))
    return int((await conn.execute(query)).scalar_one())


async def llm_usage(conn: AsyncConnection, run_id: UUID) -> tuple[int, int, list[str]]:
    """Sum a run's LLM calls from ``llm_calls``.

    Args:
        conn: Open connection.
        run_id: Run ID.

    Returns:
        Number of calls, prompt plus completion tokens reported by the providers, and the sorted
        ``provider:model`` names that answered.
    """
    totals = select(
        func.count(),
        func.coalesce(
            func.sum(func.coalesce(llm_calls.c.prompt_tokens, 0) + func.coalesce(llm_calls.c.completion_tokens, 0)), 0
        ),
    ).where(llm_calls.c.run_id == run_id)
    calls, tokens = (await conn.execute(totals)).one()
    models = select(llm_calls.c.provider, llm_calls.c.model).where(
        llm_calls.c.run_id == run_id, llm_calls.c.status == CallStatus.OK.value, llm_calls.c.model.is_not(None)
    )
    names = sorted({f"{provider}:{model}" for provider, model in (await conn.execute(models)).all()})
    return int(calls), int(tokens), names
