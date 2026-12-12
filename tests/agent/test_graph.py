from functools import cache

import pytest

from app.agent.controller import (
    OMITTED_TOOL_OUTPUT,
    TRANSITIONS,
    fit_messages,
    next_node,
    prepare_hypotheses,
    resume_state,
    stop_reason,
    triage_order,
)
from app.agent.model import (
    AgentNode,
    AgentPhase,
    AgentState,
    AgentSummary,
    BugHypothesis,
    FixResult,
    FixStatus,
    HunterTurn,
    HypothesisRecord,
    StopReason,
    TriageItem,
    TriageResult,
)
from app.core.config import Settings
from app.llm.model import ChatMessage, Role
from app.repomap.model import RepoMap
from app.runs.model import FindingStatus
from tests.agent.fakes import (
    CHUNK_HYPOTHESIS,
    WRONG_EXPECTATION_HYPOTHESIS,
    MemoryStore,
    agent_settings,
    build_context,
    hypothesis_with,
    scripted_runner,
    seeded_map,
)


@cache
def local_settings() -> Settings:
    return agent_settings()


@cache
def local_map() -> RepoMap:
    return seeded_map(local_settings())


def hypotheses(*dicts: dict) -> list[BugHypothesis]:
    return [BugHypothesis.model_validate(item) for item in dicts]


@pytest.mark.parametrize(
    ("node", "stopped", "has_hypotheses", "expected"),
    [
        (AgentNode.HUNT, True, True, AgentNode.REPORT),
        (AgentNode.HUNT, False, False, AgentNode.REPORT),
        (AgentNode.HUNT, False, True, AgentNode.TRIAGE),
        (AgentNode.TRIAGE, True, True, AgentNode.REPORT),
        (AgentNode.TRIAGE, False, True, AgentNode.VERIFY),
        (AgentNode.VERIFY, True, True, AgentNode.REPORT),
        (AgentNode.VERIFY, False, True, AgentNode.REPORT),
        (AgentNode.REPORT, False, True, AgentNode.END),
    ],
)
def test_transition_table(node: AgentNode, stopped: bool, has_hypotheses: bool, expected: AgentNode) -> None:
    records, _ = prepare_hypotheses(hypotheses(CHUNK_HYPOTHESIS), local_map(), 8) if has_hypotheses else ([], 0)
    state = AgentState(node=node, hypotheses=records, stop_reason=StopReason.DEADLINE if stopped else None)

    assert next_node(state) == expected


def test_every_node_but_end_has_a_fallback_row() -> None:
    sources = {source for source, condition, _ in TRANSITIONS if condition.value == "always"}

    assert sources == {AgentNode.HUNT, AgentNode.TRIAGE, AgentNode.VERIFY, AgentNode.FIX, AgentNode.REPORT}
    with pytest.raises(ValueError):
        next_node(AgentState(node=AgentNode.END))


def confirmed_record(fixed: bool = False) -> HypothesisRecord:
    [record] = records_of(CHUNK_HYPOTHESIS)
    fix = FixResult(seq=11, status=FixStatus.FIXED) if fixed else None
    return record.model_copy(
        update={"seq": 11, "selected": True, "status": FindingStatus.CONFIRMED, "repro_test": "code", "fix": fix}
    )


@pytest.mark.parametrize(
    ("stop", "fix_enabled", "already_fixed", "expected"),
    [
        (None, True, False, AgentNode.FIX),
        (StopReason.DEADLINE, True, False, AgentNode.FIX),
        (StopReason.TOKEN_BUDGET, True, False, AgentNode.REPORT),
        (StopReason.LLM_CALL_LIMIT, True, False, AgentNode.REPORT),
        (StopReason.SANDBOX_UNUSABLE, True, False, AgentNode.REPORT),
        (None, False, False, AgentNode.REPORT),
        (None, True, True, AgentNode.REPORT),
    ],
)
def test_verify_goes_to_fix_only_when_a_confirmed_bug_can_be_fixed(
    stop: StopReason | None, fix_enabled: bool, already_fixed: bool, expected: AgentNode
) -> None:
    state = AgentState(
        node=AgentNode.VERIFY, hypotheses=[confirmed_record(already_fixed)], stop_reason=stop, fix_enabled=fix_enabled
    )

    assert next_node(state) == expected
    assert next_node(state.model_copy(update={"node": AgentNode.FIX})) == AgentNode.REPORT


def test_prepare_drops_repeats_test_files_and_lines_past_the_end() -> None:
    found = hypotheses(
        CHUNK_HYPOTHESIS,
        hypothesis_with(claim="  CHUNK drops the last,   shorter chunk "),
        hypothesis_with(file="tests/test_chunks.py", line=2),
        hypothesis_with(line=999, claim="other"),
        hypothesis_with(file="nope.py", claim="other 2"),
        WRONG_EXPECTATION_HYPOTHESIS,
    )

    records, dropped = prepare_hypotheses(found, local_map(), 8)

    assert [record.hypothesis.function for record in records] == ["chunk", "total"]
    assert dropped == 4
    assert all(record.fingerprint.startswith("agent:") for record in records)


def test_prepare_caps_the_count() -> None:
    found = hypotheses(*[hypothesis_with(claim=f"claim {index}") for index in range(5)])

    records, dropped = prepare_hypotheses(found, local_map(), 3)

    assert (len(records), dropped) == (3, 2)


def records_of(*dicts: dict) -> list[HypothesisRecord]:
    return prepare_hypotheses(hypotheses(*dicts), local_map(), 8)[0]


def test_fallback_order_puts_higher_severity_first() -> None:
    records = records_of(WRONG_EXPECTATION_HYPOTHESIS, hypothesis_with(severity="high"))

    assert triage_order(records, None, local_map()) == [1, 0]


def test_triage_scores_win_and_unknown_indexes_are_ignored() -> None:
    records = records_of(hypothesis_with(severity="high"), WRONG_EXPECTATION_HYPOTHESIS, hypothesis_with(claim="x"))
    result = TriageResult(
        ranking=[TriageItem(index=1, score=9), TriageItem(index=7, score=10), TriageItem(index=0, score=2)]
    )

    assert triage_order(records, result, local_map()) == [1, 0, 2]


def test_fit_messages_drops_old_tool_output_then_cuts() -> None:
    settings = agent_settings(llm_max_prompt_tokens=2500, agent_hunt_map_tokens=500)
    schema = HunterTurn.model_json_schema()
    messages = [
        ChatMessage(role=Role.SYSTEM, content="system"),
        ChatMessage(role=Role.USER, content="context " * 50),
        ChatMessage(role=Role.ASSISTANT, content='{"action": "read_file"}'),
        ChatMessage(role=Role.USER, content="old output " * 400),
        ChatMessage(role=Role.ASSISTANT, content='{"action": "read_file"}'),
        ChatMessage(role=Role.USER, content="new output " * 400),
    ]

    fitted = fit_messages(messages, schema, settings)

    assert fitted[3].content == OMITTED_TOOL_OUTPUT
    assert fitted[5].content.endswith("[truncated]") and fitted[5].content.startswith("new output")
    assert fitted[1] == messages[1]


def test_fit_messages_leaves_small_prompts_alone() -> None:
    messages = [ChatMessage(role=Role.SYSTEM, content="s"), ChatMessage(role=Role.USER, content="u")]

    assert fit_messages(messages, HunterTurn.model_json_schema(), local_settings()) == messages


def test_resume_state_picks_the_start_node() -> None:
    records = records_of(CHUNK_HYPOTHESIS)

    assert resume_state(None, []).node == AgentNode.HUNT
    assert resume_state(AgentSummary(phase=AgentPhase.VERIFY, dropped=2), records).node == AgentNode.VERIFY
    assert resume_state(AgentSummary(phase=AgentPhase.VERIFY), records).hypotheses == records
    assert resume_state(AgentSummary(phase=AgentPhase.DONE), records).node == AgentNode.END


def test_stop_reasons() -> None:
    ctx, _ = build_context({}, scripted_runner({}, []), MemoryStore(), local_settings())

    assert stop_reason(ctx, AgentState()) is None
    assert stop_reason(ctx.model_copy(update={"deadline": -1.0}), AgentState()) == StopReason.DEADLINE
    assert stop_reason(ctx, AgentState(llm_calls=40)) == StopReason.LLM_CALL_LIMIT
    spent = ctx.model_copy(update={"budget": ctx.budget.model_copy(update={"used": ctx.budget.limit - 100})})
    assert stop_reason(spent, AgentState()) == StopReason.TOKEN_BUDGET
