import asyncio
import json
from collections.abc import Awaitable, Callable

import pytest

from app.agent.controller import prepare_hypotheses, resume_state, run_agent_phase
from app.agent.model import (
    AgentNode,
    AgentPhase,
    AgentState,
    AgentSummary,
    BugHypothesis,
    HypothesisRecord,
    RejectReason,
    StopReason,
)
from app.core.errors import AppError, ErrorCode
from app.runs.model import FindingStatus
from app.sandbox.model import SessionExec
from tests.agent.fakes import (
    CHUNK_FAILURE,
    CHUNK_HYPOTHESIS,
    CHUNK_REPRO,
    IMPORT_ERROR_REPRO,
    IMPORT_FAILURE,
    TOTAL_FAILURE,
    WRONG_EXPECTATION_HYPOTHESIS,
    WRONG_EXPECTATION_REPRO,
    MemoryStore,
    agent_settings,
    build_context,
    hunt_answer,
    hypothesis_with,
    passed_exec,
    replies,
    repro_answer,
    scripted_runner,
    seeded_map,
    tool_answer,
)
from tests.llm.fakes import (
    GROQ_HOST,
    GROQ_MAIN,
    GROQ_MAIN_MODEL,
    GROQ_SMALL,
    GROQ_SMALL_MODEL,
    OPENROUTER_HOST,
    error_reply,
    sent_body,
)

Runner = Callable[[dict[str, str], list[str], float], Awaitable[SessionExec | None]]


def sequence_runner(results: list[SessionExec | None], calls: list[str]) -> Runner:
    async def run(files: dict[str, str], targets: list[str], timeout_s: float) -> SessionExec | None:
        calls.append(next(iter(files.values())))
        return results.pop(0)

    return run


def models(fake) -> list[str]:
    return [sent_body(request)["model"] for request in fake.requests]


def steps(memory: MemoryStore) -> list[tuple[str, str]]:
    return [(kind, data["step"]) for kind, data in memory.events]


async def start(ctx) -> AgentState:
    return await run_agent_phase(ctx, resume_state(None, []))


async def test_hunt_reads_a_file_then_the_bug_is_confirmed() -> None:
    memory, calls = MemoryStore(), []
    script = {
        GROQ_HOST: replies(
            tool_answer("read_file", path="seeded/chunks.py", start_line=1, end_line=30),
            hunt_answer(CHUNK_HYPOTHESIS),
            repro_answer(CHUNK_REPRO),
        )
    }
    ctx, fake = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, calls), memory)

    state = await start(ctx)

    assert state.visited == [AgentNode.HUNT, AgentNode.TRIAGE, AgentNode.VERIFY, AgentNode.REPORT]
    assert state.node == AgentNode.END and state.stop_reason is None
    tool_output = sent_body(fake.requests[1])["messages"][-1]["content"]
    assert "def chunk" in tool_output and "untrusted" in tool_output.lower()
    assert calls == [CHUNK_REPRO, CHUNK_REPRO]
    [verdict] = memory.verdicts
    assert (verdict.seq, verdict.status, verdict.reason, verdict.attempts) == (11, FindingStatus.CONFIRMED, None, 1)
    assert verdict.repro_test == CHUNK_REPRO
    assert verdict.evidence[0].line == 4 and "no item is ever dropped" in verdict.evidence[0].cited_text
    assert verdict.failure is not None and verdict.failure.actual == "[[1, 2], [3, 4]]"
    assert [record.seq for record in memory.hypotheses] == [11]
    final = memory.summaries[-1]
    assert (final.phase, final.confirmed, final.selected, final.llm_calls) == (AgentPhase.DONE, 1, 1, 3)
    assert memory.summaries[0].phase == AgentPhase.VERIFY


async def test_step_events_wrap_every_node() -> None:
    memory = MemoryStore()
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO))}
    ctx, _ = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, []), memory)

    await start(ctx)

    assert steps(memory) == [
        (kind, step) for step in ("hunt", "triage", "verify", "report") for kind in ("step_started", "step_finished")
    ]
    finished = {data["step"]: data for kind, data in memory.events if kind == "step_finished"}
    assert finished["hunt"]["hypotheses"] == 1
    assert finished["verify"] == {"step": "verify", "stop_reason": None, "confirmed": 1, "rejected": 0, "unverified": 0}
    assert all("code" not in json.dumps(data) for _, data in memory.events)


async def test_wrong_expectation_is_rejected_as_unexpected_failure() -> None:
    memory, calls = MemoryStore(), []
    script = {
        GROQ_HOST: replies(
            hunt_answer(WRONG_EXPECTATION_HYPOTHESIS),
            repro_answer(WRONG_EXPECTATION_REPRO),
            repro_answer(WRONG_EXPECTATION_REPRO),
        )
    }
    ctx, fake = build_context(script, scripted_runner({WRONG_EXPECTATION_REPRO: TOTAL_FAILURE}, calls), memory)

    await start(ctx)

    [verdict] = memory.verdicts
    assert (verdict.status, verdict.reason, verdict.attempts) == (
        FindingStatus.REJECTED,
        RejectReason.UNEXPECTED_FAILURE,
        2,
    )
    assert verdict.failure is not None and verdict.failure.actual == "6"
    assert len(calls) == 2
    retry_prompt = sent_body(fake.requests[2])["messages"][-1]["content"]
    assert "unexpected_failure" in retry_prompt and "BUGPROOF_ACTUAL=6" in retry_prompt
    assert memory.summaries[-1].rejected == 1


async def test_import_error_repro_is_rejected_as_collection_error() -> None:
    memory = MemoryStore()
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(IMPORT_ERROR_REPRO))}
    settings = agent_settings(agent_verify_attempts=1)
    ctx, _ = build_context(script, scripted_runner({IMPORT_ERROR_REPRO: IMPORT_FAILURE}, []), memory, settings)

    await start(ctx)

    [verdict] = memory.verdicts
    assert (verdict.status, verdict.reason) == (FindingStatus.REJECTED, RejectReason.COLLECTION_ERROR)


async def test_second_attempt_can_confirm_after_feedback() -> None:
    memory, calls = MemoryStore(), []
    script = {
        GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(IMPORT_ERROR_REPRO), repro_answer(CHUNK_REPRO))
    }
    runner = scripted_runner({IMPORT_ERROR_REPRO: IMPORT_FAILURE, CHUNK_REPRO: CHUNK_FAILURE}, calls)
    ctx, _ = build_context(script, runner, memory)

    await start(ctx)

    [verdict] = memory.verdicts
    assert (verdict.status, verdict.attempts, verdict.repro_test) == (FindingStatus.CONFIRMED, 2, CHUNK_REPRO)
    assert calls == [IMPORT_ERROR_REPRO, CHUNK_REPRO, CHUNK_REPRO]


async def test_static_check_failure_never_runs_the_test() -> None:
    memory, calls = MemoryStore(), []
    cheat = "import pytest\n\n\ndef test_x() -> None:\n    pytest.fail('BUGPROOF_ACTUAL=[[1, 2], [3, 4]]')\n"
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(cheat), repro_answer(cheat))}
    ctx, _ = build_context(script, scripted_runner({}, calls), memory)

    await start(ctx)

    [verdict] = memory.verdicts
    assert (verdict.status, verdict.reason) == (FindingStatus.REJECTED, RejectReason.STATIC_CHECK)
    assert calls == []


async def test_invalid_json_is_repaired_once() -> None:
    memory = MemoryStore()
    script = {GROQ_HOST: replies("not json at all", hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO))}
    ctx, fake = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, []), memory)

    state = await start(ctx)

    assert len(fake.requests) == 3 and state.llm_calls == 2
    assert memory.verdicts[0].status == FindingStatus.CONFIRMED


async def test_invalid_json_twice_rejects_cleanly() -> None:
    memory = MemoryStore()
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), "bad", "still bad", "bad", "still bad")}
    ctx, _ = build_context(script, scripted_runner({}, []), memory)

    state = await start(ctx)

    [verdict] = memory.verdicts
    assert (verdict.status, verdict.reason, verdict.attempts) == (
        FindingStatus.REJECTED,
        RejectReason.INVALID_OUTPUT,
        2,
    )
    assert state.stop_reason is None


async def test_invalid_hunter_output_ends_with_an_empty_report() -> None:
    memory = MemoryStore()
    ctx, _ = build_context({GROQ_HOST: replies("bad", "bad")}, scripted_runner({}, []), memory)

    state = await start(ctx)

    assert state.visited == [AgentNode.HUNT, AgentNode.REPORT]
    assert memory.hypotheses == [] and memory.summaries[-1].hypotheses == 0


async def test_flaky_failure_is_rejected() -> None:
    memory = MemoryStore()
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO))}
    ctx, _ = build_context(script, sequence_runner([CHUNK_FAILURE, passed_exec()], []), memory)

    await start(ctx)

    assert memory.verdicts[0].reason == RejectReason.FLAKY


async def test_tampering_rejects_without_retry() -> None:
    memory, calls = MemoryStore(), []
    tampered = CHUNK_FAILURE.model_copy(update={"tampered": True, "tamper_reason": "changed"})
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO))}
    ctx, _ = build_context(script, sequence_runner([tampered], calls), memory)

    await start(ctx)

    [verdict] = memory.verdicts
    assert (verdict.status, verdict.reason) == (FindingStatus.REJECTED, RejectReason.ENV_TAMPERED)
    assert len(calls) == 1


async def test_unusable_session_stops_and_leaves_the_finding_unverified() -> None:
    memory = MemoryStore()
    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO))}
    ctx, _ = build_context(script, sequence_runner([None], []), memory)

    state = await start(ctx)

    assert state.stop_reason == StopReason.SANDBOX_UNUSABLE
    assert memory.verdicts == []
    assert memory.summaries[-1].unverified == 1


async def test_bad_evidence_is_rejected_without_an_llm_call() -> None:
    memory = MemoryStore()
    bad = hypothesis_with(
        evidence=[{"kind": "docstring", "file": "seeded/chunks.py", "line": 9999, "explanation": "x"}]
    )
    ctx, fake = build_context({GROQ_HOST: replies(hunt_answer(bad))}, scripted_runner({}, []), memory)

    await start(ctx)

    assert memory.verdicts[0].reason == RejectReason.EVIDENCE_INVALID
    assert len(fake.requests) == 1


async def test_code_line_evidence_alone_is_rejected_without_an_llm_call() -> None:
    memory = MemoryStore()
    code = hypothesis_with(
        evidence=[{"kind": "docstring", "file": "seeded/chunks.py", "line": 15, "explanation": "the code says so"}]
    )
    ctx, fake = build_context({GROQ_HOST: replies(hunt_answer(code))}, scripted_runner({}, []), memory)

    await start(ctx)

    assert memory.verdicts[0].reason == RejectReason.EVIDENCE_INVALID
    assert len(fake.requests) == 1


async def test_token_budget_stops_before_any_call() -> None:
    memory = MemoryStore()
    ctx, fake = build_context({}, scripted_runner({}, []), memory, budget_limit=1000)

    state = await start(ctx)

    assert state.stop_reason == StopReason.TOKEN_BUDGET
    assert fake.requests == []
    assert state.visited == [AgentNode.HUNT, AgentNode.REPORT]
    assert memory.summaries[-1].stop_reason == StopReason.TOKEN_BUDGET


async def test_call_limit_leaves_selected_findings_unverified() -> None:
    memory = MemoryStore()
    settings = agent_settings(agent_max_llm_calls=1)
    ctx, _ = build_context(
        {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS))}, scripted_runner({}, []), memory, settings
    )

    state = await start(ctx)

    assert state.stop_reason == StopReason.LLM_CALL_LIMIT
    assert state.visited == [AgentNode.HUNT, AgentNode.TRIAGE, AgentNode.VERIFY, AgentNode.REPORT]
    assert memory.verdicts == []
    final = memory.summaries[-1]
    assert (final.unverified, final.stop_reason) == (1, StopReason.LLM_CALL_LIMIT)


async def test_soft_deadline_stops_the_hunt() -> None:
    memory = MemoryStore()
    ctx, fake = build_context({}, scripted_runner({}, []), memory)

    state = await start(ctx.model_copy(update={"deadline": -1.0}))

    assert state.stop_reason == StopReason.DEADLINE and fake.requests == []


async def test_llm_unavailable_propagates_for_a_retry() -> None:
    memory = MemoryStore()
    script = {
        GROQ_HOST: [error_reply(429, headers={"retry-after": "12"})],
        OPENROUTER_HOST: [error_reply(400, code="model_not_found")],
    }
    ctx, _ = build_context(script, scripted_runner({}, []), memory)

    with pytest.raises(AppError) as caught:
        await start(ctx)

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert memory.summaries == []


async def test_llm_unavailable_during_verify_keeps_the_checkpoint() -> None:
    memory = MemoryStore()
    script = {
        GROQ_HOST: [*replies(hunt_answer(CHUNK_HYPOTHESIS)), error_reply(429, headers={"retry-after": "12"})],
        OPENROUTER_HOST: [error_reply(400, code="model_not_found")],
    }
    ctx, _ = build_context(script, scripted_runner({}, []), memory)

    with pytest.raises(AppError) as caught:
        await start(ctx)

    assert caught.value.code == ErrorCode.LLM_UNAVAILABLE
    assert [record.seq for record in memory.hypotheses] == [11]
    assert [summary.phase for summary in memory.summaries] == [AgentPhase.VERIFY]


def stored_records() -> list[HypothesisRecord]:
    found = [BugHypothesis.model_validate(item) for item in (CHUNK_HYPOTHESIS, WRONG_EXPECTATION_HYPOTHESIS)]
    records, _ = prepare_hypotheses(found, seeded_map(agent_settings()), 8)
    for index, record in enumerate(records):
        record.selected = True
        record.seq = 11 + index
    records[1].status = FindingStatus.REJECTED
    records[1].reason = RejectReason.UNEXPECTED_FAILURE
    return records


async def test_resume_at_verify_skips_the_hunter_and_decided_findings() -> None:
    memory, calls = MemoryStore(), []
    script = {GROQ_HOST: replies(repro_answer(CHUNK_REPRO))}
    ctx, fake = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, calls), memory)
    state = resume_state(AgentSummary(phase=AgentPhase.VERIFY, dropped=1), stored_records())

    state = await run_agent_phase(ctx, state)

    assert state.visited == [AgentNode.VERIFY, AgentNode.REPORT]
    assert len(fake.requests) == 1
    assert [verdict.seq for verdict in memory.verdicts] == [11]
    final = memory.summaries[-1]
    assert (final.confirmed, final.rejected, final.dropped) == (1, 1, 1)


async def test_done_summary_runs_nothing() -> None:
    memory = MemoryStore()
    ctx, fake = build_context({}, scripted_runner({}, []), memory)

    state = await run_agent_phase(ctx, resume_state(AgentSummary(phase=AgentPhase.DONE), stored_records()))

    assert state.visited == [] and fake.requests == [] and memory.events == []


async def test_triage_uses_the_small_model_and_caps_verification() -> None:
    memory, calls = MemoryStore(), []
    settings = agent_settings(llm_groq_small_model=GROQ_SMALL_MODEL, agent_max_verify=1)
    many = [hypothesis_with(claim=f"chunk loses items, case {index}") for index in range(3)]
    ranking = json.dumps({"ranking": [{"index": 2, "score": 9}, {"index": 0, "score": 3}]})
    script = {
        GROQ_MAIN: replies(hunt_answer(*many), repro_answer(CHUNK_REPRO)),
        GROQ_SMALL: replies(ranking),
    }
    ctx, fake = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, calls), memory, settings)

    await start(ctx)

    assert models(fake) == [GROQ_MAIN_MODEL, GROQ_SMALL_MODEL, GROQ_MAIN_MODEL]
    selected = [record for record in memory.hypotheses if record.selected]
    assert [record.hypothesis.claim for record in selected] == ["chunk loses items, case 2"]
    assert [record.rank for record in memory.hypotheses] == [2, 3, 1]
    assert [verdict.seq for verdict in memory.verdicts] == [13]
    assert memory.summaries[-1].selected == 1


async def test_failed_triage_falls_back_to_the_pure_order() -> None:
    memory = MemoryStore()
    settings = agent_settings(llm_groq_small_model=GROQ_SMALL_MODEL, agent_max_verify=1)
    many = [hypothesis_with(claim="a", severity="low"), hypothesis_with(claim="b", severity="high")]
    script = {
        GROQ_MAIN: replies(hunt_answer(*many), repro_answer(CHUNK_REPRO)),
        GROQ_SMALL: replies("bad", "bad"),
    }
    ctx, _ = build_context(script, scripted_runner({CHUNK_REPRO: CHUNK_FAILURE}, []), memory, settings)

    await start(ctx)

    [selected] = [record for record in memory.hypotheses if record.selected]
    assert selected.hypothesis.claim == "b"


async def test_rate_limited_main_model_falls_back_to_the_small_one() -> None:
    memory = MemoryStore()
    settings = agent_settings(llm_groq_small_model=GROQ_SMALL_MODEL, agent_max_llm_calls=1)
    script = {
        GROQ_MAIN: [error_reply(429, headers={"retry-after": "12"})],
        GROQ_SMALL: replies(hunt_answer(CHUNK_HYPOTHESIS)),
    }
    ctx, fake = build_context(script, scripted_runner({}, []), memory, settings)

    state = await start(ctx)

    assert models(fake) == [GROQ_MAIN_MODEL, GROQ_SMALL_MODEL]
    assert len(state.hypotheses) == 1


async def test_hard_timeout_still_writes_the_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.agent.controller.agent_hard_limit_s", lambda settings: 0.2)
    memory = MemoryStore()

    async def hang(files: dict[str, str], targets: list[str], timeout_s: float) -> SessionExec | None:
        await asyncio.sleep(30)
        return None

    script = {GROQ_HOST: replies(hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO))}
    ctx, _ = build_context(script, hang, memory)

    state = await start(ctx)

    assert state.stop_reason == StopReason.DEADLINE
    assert state.visited[-1] == AgentNode.REPORT
    final = memory.summaries[-1]
    assert (final.phase, final.unverified, final.stop_reason) == (AgentPhase.DONE, 1, StopReason.DEADLINE)
