import json
from collections.abc import Callable
from typing import Any

from app.agent.controller import prepare_hypotheses, resume_state, run_agent_phase
from app.agent.model import (
    AgentNode,
    AgentPhase,
    AgentState,
    AgentSummary,
    BugHypothesis,
    CodeEdit,
    FixReason,
    FixResult,
    FixStatus,
    HypothesisRecord,
    StopReason,
)
from app.agent.prompts import REPRO_FILE
from app.runs.model import FindingStatus
from app.sandbox.model import (
    BaselineStatus,
    JunitReport,
    ReportState,
    SandboxReport,
    SessionExec,
    TestCaseResult,
    TestOutcome,
)
from tests.agent.fakes import (
    CHUNK_FAILURE,
    CHUNK_HYPOTHESIS,
    CHUNK_REPRO,
    TOTAL_FAILURE,
    WRONG_EXPECTATION_HYPOTHESIS,
    WRONG_EXPECTATION_REPRO,
    MemoryStore,
    agent_settings,
    build_context,
    hunt_answer,
    passed_exec,
    replies,
    repro_answer,
)
from tests.llm.fakes import GROQ_HOST, sent_body

CHUNKS = "seeded/chunks.py"
BUGGY_RANGE = "range(0, len(items) - size + 1, size)"
FIXED_RANGE = "range(0, len(items), size)"
SHORT_RANGE = "range(0, len(items) - size, size)"
OVERSHOOT_RANGE = "range(0, len(items) + 1, size)"
GUARD = '    if size < 1:\n        raise ValueError("size must be at least 1")\n'
SPECIAL_CASE = "    if list(items) == [1, 2, 3, 4, 5] and size == 2:\n        return [[1, 2], [3, 4], [5]]\n"
EVEN = "tests.test_chunks::test_even_split"
TOTAL = "tests.test_chunks::test_total"
TOTAL_BUG = {
    **WRONG_EXPECTATION_HYPOTHESIS,
    "claim": "total misses one",
    "predicted_actual": {"kind": "returns", "value": "6"},
}

Call = tuple[dict[str, str], list[str]]


def fix_answer(*edits: tuple[str, str, str], rationale: str = "fix the range") -> str:
    patch = {"edits": [{"file": f, "search": s, "replace": r} for f, s, r in edits], "rationale": rationale}
    return json.dumps({"action": "final", "patch": patch})


def range_fix(replace: str) -> str:
    return fix_answer((CHUNKS, BUGGY_RANGE, replace))


def case(nodeid: str, outcome: TestOutcome, message: str | None = None) -> TestCaseResult:
    return TestCaseResult(nodeid=nodeid, outcome=outcome, message=message, details=message)


def suite_result(*cases: TestCaseResult) -> SessionExec:
    failed = sum(item.outcome == TestOutcome.FAILED for item in cases)
    junit = JunitReport(
        state=ReportState.OK, tests=list(cases), total=len(cases), passed=len(cases) - failed, failed=failed
    )
    return SessionExec(exit_code=1 if failed else 0, junit=junit)


def seeded_baseline() -> SandboxReport:
    cases = [case(EVEN, TestOutcome.PASSED), case(TOTAL, TestOutcome.PASSED)]
    return SandboxReport(
        status=BaselineStatus.PASSED, image_id="sha256:fake", container="fake", total=2, passed=2, tests=cases
    )


def chunk_behavior(text: str) -> tuple[bool, bool]:
    """How the fake session judges patched ``chunks.py``: (repro passes, suite passes)."""
    if FIXED_RANGE in text or "[[1, 2], [3, 4], [5]]" in text:
        return True, True
    if OVERSHOOT_RANGE in text:
        return True, False
    return False, True


def session_fakes(
    calls: list[Call], suite_calls: list[dict[str, str]], on_repro: Callable[[int], None] | None = None
) -> tuple[Any, Any]:
    async def run(files: dict[str, str], targets: list[str], timeout_s: float) -> SessionExec | None:
        calls.append((dict(files), list(targets)))
        if on_repro is not None:
            on_repro(len(calls))
        if CHUNKS not in files:
            return {CHUNK_REPRO: CHUNK_FAILURE, WRONG_EXPECTATION_REPRO: TOTAL_FAILURE}[files[REPRO_FILE]]
        return passed_exec() if chunk_behavior(files[CHUNKS])[0] else CHUNK_FAILURE

    async def suite(files: dict[str, str]) -> SessionExec | None:
        suite_calls.append(dict(files))
        if chunk_behavior(files[CHUNKS])[1]:
            return suite_result(case(EVEN, TestOutcome.PASSED), case(TOTAL, TestOutcome.PASSED))
        return suite_result(
            case(EVEN, TestOutcome.FAILED, "assert [[1, 2], [3, 4], []] == [[1, 2], [3, 4]]"),
            case(TOTAL, TestOutcome.PASSED),
        )

    return run, suite


def fixing_context(answers: list[str], memory: MemoryStore, calls: list[Call], suite_calls: list, **kwargs: Any):
    run, suite = session_fakes(calls, suite_calls, kwargs.pop("on_repro", None))
    settings = agent_settings(**{"agent_fix_enabled": True, **kwargs.pop("settings", {})})
    return build_context(
        {GROQ_HOST: replies(*answers)},
        run,
        memory,
        settings=settings,
        suite=suite,
        baseline=seeded_baseline(),
        **kwargs,
    )


def prompt(fake: Any, index: int) -> str:
    return "\n".join(message["content"] for message in sent_body(fake.requests[index])["messages"])


async def start(ctx: Any) -> AgentState:
    return await run_agent_phase(ctx, resume_state(None, []))


async def test_a_confirmed_bug_is_fixed_after_the_repro_and_the_suite_pass() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO), range_fix(FIXED_RANGE)]
    ctx, fake = fixing_context(answers, memory, calls, suite_calls)

    state = await start(ctx)

    assert state.visited == [AgentNode.HUNT, AgentNode.TRIAGE, AgentNode.VERIFY, AgentNode.FIX, AgentNode.REPORT]
    [fix] = memory.fixes
    assert (fix.seq, fix.status, fix.reason, fix.attempts, fix.warnings) == (11, FixStatus.FIXED, None, 1, [])
    assert fix.edits == [CodeEdit(file=CHUNKS, search=BUGGY_RANGE, replace=FIXED_RANGE)]
    assert fix.diff is not None and fix.diff.startswith(f"--- a/{CHUNKS}\n+++ b/{CHUNKS}\n")
    assert fix.suite is not None and fix.suite.ok and fix.suite.passed == 2
    assert [targets for _, targets in calls] == [[REPRO_FILE], [REPRO_FILE], [REPRO_FILE]]
    fix_files, _ = calls[2]
    assert set(fix_files) == {CHUNKS, REPRO_FILE} and FIXED_RANGE in fix_files[CHUNKS]
    assert fix_files[REPRO_FILE] == CHUNK_REPRO
    assert [set(files) for files in suite_calls] == [{CHUNKS}]
    assert state.hypotheses[0].status == FindingStatus.FIXED
    final = memory.summaries[-1]
    assert (final.phase, final.confirmed, final.fixed, final.fix_failed, final.fix_flagged) == (
        AgentPhase.DONE,
        1,
        1,
        0,
        0,
    )
    assert (final.stop_reason, final.fix_stop_reason, final.llm_calls) == (None, None, 3)
    fixer_prompt = prompt(fake, 2)
    assert "seeded/chunks.py lines 1-15 (current code):\ndef chunk(items: list, size: int)" in fixer_prompt
    assert CHUNK_REPRO.strip() in fixer_prompt and "untrusted" in fixer_prompt.lower()
    finished = {data["step"]: data for kind, data in memory.events if kind == "step_finished"}
    assert finished["fix"] == {"step": "fix", "stop_reason": None, "fixed": 1, "fix_failed": 0, "flagged": 0}
    assert all("def " not in json.dumps(data) for _, data in memory.events)


async def test_each_failed_attempt_is_shown_to_the_next_one() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [
        hunt_answer(CHUNK_HYPOTHESIS),
        repro_answer(CHUNK_REPRO),
        range_fix(SHORT_RANGE),
        range_fix(OVERSHOOT_RANGE),
        range_fix(FIXED_RANGE),
    ]
    ctx, fake = fixing_context(answers, memory, calls, suite_calls)

    await start(ctx)

    [fix] = memory.fixes
    assert (fix.status, fix.attempts, fix.output) == (FixStatus.FIXED, 3, None)
    assert len(suite_calls) == 2
    second, third = prompt(fake, 3), prompt(fake, 4)
    assert "Your previous patch did not work" in second and "the repro tests still fail" in second
    assert "BUGPROOF_ACTUAL=[[1, 2], [3, 4]]" in second
    assert f"New failures: {EVEN}" in third and "assert [[1, 2], [3, 4], []] == [[1, 2], [3, 4]]" in third


async def test_three_failed_attempts_leave_the_bug_confirmed_but_not_fixed() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [
        hunt_answer(CHUNK_HYPOTHESIS),
        repro_answer(CHUNK_REPRO),
        fix_answer(("tests/test_chunks.py", "== [[1, 2], [3, 4]]", "== [[1, 2], [3, 4], []]")),
        fix_answer((CHUNKS, "range(0, len(items) - 7, size)", FIXED_RANGE)),
        range_fix(OVERSHOOT_RANGE),
    ]
    ctx, fake = fixing_context(answers, memory, calls, suite_calls)

    state = await start(ctx)

    [fix] = memory.fixes
    assert (fix.status, fix.reason, fix.attempts, fix.edits, fix.diff) == (
        FixStatus.FAILED,
        FixReason.REGRESSION,
        3,
        [],
        None,
    )
    assert fix.suite is not None and fix.suite.lost_passes == [EVEN] and EVEN in (fix.output or "")
    assert "test files cannot be changed" in prompt(fake, 3)
    assert "the search text was not found" in prompt(fake, 4)
    assert state.hypotheses[0].status == FindingStatus.CONFIRMED
    final = memory.summaries[-1]
    assert (final.confirmed, final.fixed, final.fix_failed) == (1, 0, 1)


async def test_a_patch_that_special_cases_the_repro_input_is_fixed_but_flagged() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [
        hunt_answer(CHUNK_HYPOTHESIS),
        repro_answer(CHUNK_REPRO),
        fix_answer((CHUNKS, GUARD, GUARD + SPECIAL_CASE)),
    ]
    ctx, _ = fixing_context(answers, memory, calls, suite_calls)

    await start(ctx)

    [fix] = memory.fixes
    assert fix.status == FixStatus.FIXED and len(fix.warnings) == 3
    assert "new comparison with the repro test's value [1, 2, 3, 4, 5]" in fix.warnings[0]
    final = memory.summaries[-1]
    assert (final.fixed, final.fix_flagged) == (1, 1)
    finished = {data["step"]: data for kind, data in memory.events if kind == "step_finished"}
    assert finished["fix"]["flagged"] == 1


async def test_tampering_during_a_fix_run_ends_that_fix() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO), range_fix(FIXED_RANGE)]
    ctx, _ = fixing_context(answers, memory, calls, suite_calls)
    honest = ctx.run_repro

    async def tampering(files: dict[str, str], targets: list[str], timeout_s: float) -> SessionExec | None:
        result = await honest(files, targets, timeout_s)
        return result.model_copy(update={"tampered": True}) if CHUNKS in files and result else result

    ctx.run_repro = tampering

    await start(ctx)

    [fix] = memory.fixes
    assert (fix.status, fix.reason, fix.attempts) == (FixStatus.FAILED, FixReason.ENV_TAMPERED, 1)
    assert suite_calls == []


async def test_an_unusable_session_stops_fixing_without_a_verdict() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO), range_fix(FIXED_RANGE)]
    ctx, _ = fixing_context(answers, memory, calls, suite_calls)

    async def gone(files: dict[str, str]) -> SessionExec | None:
        return None

    ctx.run_suite = gone

    state = await start(ctx)

    assert memory.fixes == [] and state.fix_stop_reason == StopReason.SANDBOX_UNUSABLE
    final = memory.summaries[-1]
    assert (final.stop_reason, final.fix_stop_reason, final.confirmed, final.fixed) == (
        None,
        StopReason.SANDBOX_UNUSABLE,
        1,
        0,
    )


async def test_the_fix_deadline_stops_before_the_suite_and_records_it() -> None:
    memory, calls, suite_calls, now = MemoryStore(), [], [], [0.0]
    answers = [hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO), range_fix(FIXED_RANGE)]

    def jump(count: int) -> None:
        if count == 3:
            now[0] = 10_000.0

    ctx, _ = fixing_context(answers, memory, calls, suite_calls, on_repro=jump)
    ctx.clock = lambda: now[0]

    await start(ctx)

    [fix] = memory.fixes
    assert (fix.status, fix.reason, fix.attempts) == (FixStatus.FAILED, FixReason.STOPPED, 1)
    assert suite_calls == []
    assert memory.summaries[-1].fix_stop_reason == StopReason.DEADLINE


async def test_the_verify_deadline_does_not_take_the_fix_time() -> None:
    memory, calls, suite_calls, now = MemoryStore(), [], [], [0.0]
    answers = [
        hunt_answer(CHUNK_HYPOTHESIS, WRONG_EXPECTATION_HYPOTHESIS),
        repro_answer(CHUNK_REPRO),
        range_fix(FIXED_RANGE),
    ]

    def jump(count: int) -> None:
        if count == 2:
            now[0] = 500.0

    ctx, _ = fixing_context(answers, memory, calls, suite_calls, on_repro=jump)
    ctx.clock = lambda: now[0]
    ctx.deadline = 100.0

    state = await start(ctx)

    assert state.visited == [AgentNode.HUNT, AgentNode.TRIAGE, AgentNode.VERIFY, AgentNode.FIX, AgentNode.REPORT]
    assert [fix.status for fix in memory.fixes] == [FixStatus.FIXED]
    final = memory.summaries[-1]
    assert (final.stop_reason, final.fix_stop_reason, final.fixed, final.unverified) == (
        StopReason.DEADLINE,
        None,
        1,
        1,
    )


async def test_two_bugs_are_fixed_one_on_top_of_the_other() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [
        hunt_answer(CHUNK_HYPOTHESIS, TOTAL_BUG),
        repro_answer(CHUNK_REPRO),
        repro_answer(WRONG_EXPECTATION_REPRO),
        range_fix(FIXED_RANGE),
        fix_answer((CHUNKS, "    return sum(values)\n", "    return sum(values) + 1\n"), rationale="count one more"),
    ]
    ctx, fake = fixing_context(answers, memory, calls, suite_calls)

    state = await start(ctx)

    assert [(fix.seq, fix.status) for fix in memory.fixes] == [(11, FixStatus.FIXED), (12, FixStatus.FIXED)]
    second_files, second_targets = calls[-1]
    assert second_targets == [REPRO_FILE, "test_bugproof_fixed_11.py"]
    assert second_files["test_bugproof_fixed_11.py"] == CHUNK_REPRO
    assert second_files[REPRO_FILE] == WRONG_EXPECTATION_REPRO
    assert FIXED_RANGE in second_files[CHUNKS] and "sum(values) + 1" in second_files[CHUNKS]
    assert FIXED_RANGE in suite_calls[-1][CHUNKS] and "sum(values) + 1" in suite_calls[-1][CHUNKS]
    second_diff = memory.fixes[1].diff or ""
    assert "+    return sum(values) + 1" in second_diff and BUGGY_RANGE not in second_diff
    assert "Files already changed by earlier fixes (shown as changed): seeded/chunks.py" in prompt(fake, 4)
    assert "seeded/chunks.py lines 18-27 (current code):\ndef total(" in prompt(fake, 4)
    assert all(record.status == FindingStatus.FIXED for record in state.hypotheses)


def stored(record: HypothesisRecord, **changes: Any) -> HypothesisRecord:
    return record.model_copy(update={"selected": True, **changes})


async def test_a_retried_attempt_replays_stored_fixes_and_fixes_the_rest() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [fix_answer((CHUNKS, "    return sum(values)\n", "    return sum(values) + 1\n"))]
    ctx, _ = fixing_context(answers, memory, calls, suite_calls)
    found = [BugHypothesis.model_validate(item) for item in (CHUNK_HYPOTHESIS, TOTAL_BUG)]
    first, second = prepare_hypotheses(found, ctx.repo_map, 8)[0]
    chunk_fix = FixResult(
        seq=11,
        status=FixStatus.FIXED,
        attempts=1,
        edits=[CodeEdit(file=CHUNKS, search=BUGGY_RANGE, replace=FIXED_RANGE)],
    )
    records = [
        stored(first, seq=11, rank=1, status=FindingStatus.FIXED, repro_test=CHUNK_REPRO, fix=chunk_fix),
        stored(second, seq=12, rank=2, status=FindingStatus.CONFIRMED, repro_test=WRONG_EXPECTATION_REPRO),
    ]
    summary = AgentSummary(phase=AgentPhase.VERIFY, hypotheses=2, selected=2)

    state = await run_agent_phase(ctx, resume_state(summary, records))

    assert state.visited == [AgentNode.VERIFY, AgentNode.FIX, AgentNode.REPORT]
    assert [(fix.seq, fix.status) for fix in memory.fixes] == [(12, FixStatus.FIXED)]
    [(files, targets)] = calls
    assert targets == [REPRO_FILE, "test_bugproof_fixed_11.py"]
    assert FIXED_RANGE in files[CHUNKS] and "sum(values) + 1" in files[CHUNKS]
    assert memory.summaries[-1].fixed == 2


async def test_fixing_turned_off_ends_after_verify() -> None:
    memory, calls, suite_calls = MemoryStore(), [], []
    answers = [hunt_answer(CHUNK_HYPOTHESIS), repro_answer(CHUNK_REPRO)]
    ctx, _ = fixing_context(answers, memory, calls, suite_calls, settings={"agent_fix_enabled": False})

    state = await start(ctx)

    assert state.visited == [AgentNode.HUNT, AgentNode.TRIAGE, AgentNode.VERIFY, AgentNode.REPORT]
    assert memory.fixes == [] and suite_calls == []
