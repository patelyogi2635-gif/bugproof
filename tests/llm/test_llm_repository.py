from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import Settings
from app.core.errors import AppError
from app.llm.controller import build_llm_runtime, complete
from app.llm.model import CallRecord, CallStatus, ProviderName
from app.llm.repository import insert_llm_call, llm_calls, load_run_budget, make_db_recorder, sum_charged_tokens
from tests.llm.fakes import GROQ_HOST, chat_reply, llm_settings, scripted_transport, user_request

SHA = "a" * 40


async def create_run(engine: AsyncEngine) -> UUID:
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO runs (id, repo_full_name, repo_url, ref, commit_sha) "
                    "VALUES (gen_random_uuid(), 'a/b', 'https://github.com/a/b', 'main', :sha) RETURNING id"
                ),
                {"sha": SHA},
            )
        ).scalar_one()


def call_record(run_id: UUID | None, charged: int, status: CallStatus = CallStatus.OK) -> CallRecord:
    return CallRecord(
        run_id=run_id,
        step="hunt",
        provider=ProviderName.GROQ,
        model="openai/gpt-oss-120b",
        attempt=0,
        status=status,
        prompt_tokens=charged,
        completion_tokens=0,
        estimated_tokens=charged + 10,
        charged_tokens=charged,
        latency_ms=12,
    )


async def test_records_are_stored_and_summed_per_run(db_engine: AsyncEngine) -> None:
    run_id = await create_run(db_engine)
    other = await create_run(db_engine)
    async with db_engine.begin() as conn:
        await insert_llm_call(conn, call_record(run_id, 100))
        await insert_llm_call(conn, call_record(run_id, 0, CallStatus.RATE_LIMITED))
        await insert_llm_call(conn, call_record(run_id, 50, CallStatus.TIMEOUT))
        await insert_llm_call(conn, call_record(other, 7))
        await insert_llm_call(conn, call_record(None, 9))

    async with db_engine.connect() as conn:
        assert await sum_charged_tokens(conn, run_id) == 150
        assert await sum_charged_tokens(conn, other) == 7


async def test_budget_resumes_from_earlier_attempts(db_engine: AsyncEngine, settings: Settings) -> None:
    run_id = await create_run(db_engine)
    async with db_engine.begin() as conn:
        await insert_llm_call(conn, call_record(run_id, 1234))

    budget = await load_run_budget(db_engine, run_id, settings)

    assert budget.used == 1234
    assert budget.limit == settings.llm_run_token_budget
    assert budget.run_id == run_id


async def test_db_recorder_stores_real_calls_without_text(db_engine: AsyncEngine) -> None:
    run_id = await create_run(db_engine)
    settings = llm_settings()
    budget = await load_run_budget(db_engine, run_id, settings)
    requests: list = []
    runtime = build_llm_runtime(
        settings,
        transport=scripted_transport({GROQ_HOST: [chat_reply("SECRET_ANSWER_TEXT")]}, requests),
        recorder=make_db_recorder(db_engine, settings),
    )
    try:
        await complete(runtime, user_request("SECRET_PROMPT_TEXT", step="hunt"), budget)
    finally:
        await runtime.http.aclose()

    async with db_engine.connect() as conn:
        rows = (await conn.execute(llm_calls.select())).mappings().all()
    assert len(rows) == 1
    row = dict(rows[0])
    assert (row["run_id"], row["step"], row["provider"], row["status"]) == (run_id, "hunt", "groq", "ok")
    assert row["charged_tokens"] == 15
    assert "SECRET" not in str(row)


async def test_deleting_a_run_deletes_its_calls(db_engine: AsyncEngine) -> None:
    run_id = await create_run(db_engine)
    async with db_engine.begin() as conn:
        await insert_llm_call(conn, call_record(run_id, 5))
        await conn.execute(text("DELETE FROM runs WHERE id = :id"), {"id": run_id})
        assert await sum_charged_tokens(conn, run_id) == 0


@pytest.mark.parametrize(
    ("column", "value"), [("status", "exploded"), ("charged_tokens", -1), ("prompt_tokens", -5), ("attempt", -1)]
)
async def test_checks_reject_bad_values(db_engine: AsyncEngine, column: str, value: object) -> None:
    values = call_record(None, 1).model_dump(mode="json") | {column: value}
    with pytest.raises(IntegrityError):
        async with db_engine.begin() as conn:
            await conn.execute(llm_calls.insert().values(**values))


@pytest.mark.parametrize("status", list(CallStatus))
async def test_check_accepts_every_status(db_engine: AsyncEngine, status: CallStatus) -> None:
    async with db_engine.begin() as conn:
        await insert_llm_call(conn, call_record(None, 1, status))


async def test_recorder_maps_database_trouble_to_app_error(settings: Settings) -> None:
    engine = create_async_engine("postgresql+asyncpg://nobody:wrong@127.0.0.1:1/none")
    record = make_db_recorder(engine, settings.model_copy(update={"db_connect_timeout_s": 0.5}))
    try:
        with pytest.raises(AppError):
            await record(call_record(None, 1))
    finally:
        await engine.dispose()
