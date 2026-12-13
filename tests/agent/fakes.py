import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.agent.model import AgentContext, AgentStore, AgentSummary, FixResult, HypothesisRecord, Verdict
from app.core.config import Settings
from app.llm.model import RunBudget
from app.repomap.controller import build_repo_map
from app.repomap.model import RepoMap
from app.sandbox.model import (
    BaselineStatus,
    JunitReport,
    ReportState,
    SandboxReport,
    SessionExec,
    TestCaseResult,
    TestOutcome,
)
from tests.llm.fakes import chat_reply, fake_llm, llm_settings
from tests.sandbox.docker_helpers import small_settings

SEEDED = Path(__file__).parent / "fixtures" / "seeded"
FIRST_AGENT_SEQ = 11

CHUNK_HYPOTHESIS: dict[str, Any] = {
    "file": "seeded/chunks.py",
    "line": 15,
    "function": "chunk",
    "claim": "chunk drops the last, shorter chunk",
    "expected": "chunk([1, 2, 3, 4, 5], 2) returns [[1, 2], [3, 4], [5]]",
    "predicted_actual": {"kind": "returns", "value": "[[1, 2], [3, 4]]"},
    "evidence": [
        {
            "kind": "docstring",
            "file": "seeded/chunks.py",
            "line": 4,
            "explanation": "The docstring says the last list may be shorter and no item is dropped.",
        }
    ],
    "test_idea": "call chunk([1, 2, 3, 4, 5], 2) and compare with [[1, 2], [3, 4], [5]]",
    "severity": "medium",
}
WRONG_EXPECTATION_HYPOTHESIS: dict[str, Any] = {
    "file": "seeded/chunks.py",
    "line": 27,
    "function": "total",
    "claim": "total adds one value too few",
    "expected": "total([1, 2, 3]) returns 7",
    "predicted_actual": {"kind": "returns", "value": "5"},
    "evidence": [
        {
            "kind": "docstring",
            "file": "seeded/chunks.py",
            "line": 25,
            "explanation": "The docstring promises the sum of the values.",
        }
    ],
    "test_idea": "call total([1, 2, 3]) and compare with 7",
    "severity": "low",
}
CHUNK_REPRO = """from seeded.chunks import chunk


def test_last_chunk_is_kept() -> None:
    actual = chunk([1, 2, 3, 4, 5], 2)
    assert actual == [[1, 2], [3, 4], [5]], f"BUGPROOF_ACTUAL={actual!r}"
"""
WRONG_EXPECTATION_REPRO = """from seeded.chunks import total


def test_total() -> None:
    actual = total([1, 2, 3])
    assert actual == 7, f"BUGPROOF_ACTUAL={actual!r}"
"""
IMPORT_ERROR_REPRO = """from seeded.chunkz import chunk


def test_chunk() -> None:
    actual = chunk([1], 1)
    assert actual == [[1]], f"BUGPROOF_ACTUAL={actual!r}"
"""


def hypothesis_with(**changes: Any) -> dict[str, Any]:
    """Copy the seeded chunk hypothesis with some fields changed.

    Args:
        **changes: Field overrides.

    Returns:
        Hypothesis dict.
    """
    return {**CHUNK_HYPOTHESIS, **changes}


def hunt_answer(*hypotheses: dict[str, Any]) -> str:
    """Hunter final answer JSON.

    Args:
        *hypotheses: Hypothesis dicts.

    Returns:
        JSON text.
    """
    return json.dumps({"action": "final", "hypotheses": list(hypotheses)})


def repro_answer(code: str) -> str:
    """Verifier final answer JSON.

    Args:
        code: Test file.

    Returns:
        JSON text.
    """
    return json.dumps({"action": "final", "repro": {"code": code, "rationale": "shows the bug"}})


def tool_answer(action: str, **fields: Any) -> str:
    """Tool call turn JSON.

    Args:
        action: Tool name.
        **fields: Tool fields.

    Returns:
        JSON text.
    """
    return json.dumps({"action": action, **fields})


def replies(*contents: str) -> list:
    """Scripted chat replies.

    Args:
        *contents: Answer texts.

    Returns:
        Replies for ``fake_llm``.
    """
    return [chat_reply(content, prompt_tokens=100, completion_tokens=50) for content in contents]


def failed_exec(message: str, details: str | None = None, nodeid: str = "test_bugproof_repro::test_x") -> SessionExec:
    """A session run where one test failed in its call phase.

    Args:
        message: pytest's failure message.
        details: Traceback.
        nodeid: Test ID.

    Returns:
        The run.
    """
    case = TestCaseResult(nodeid=nodeid, outcome=TestOutcome.FAILED, message=message, details=details or message)
    junit = JunitReport(state=ReportState.OK, tests=[case], total=1, failed=1)
    return SessionExec(exit_code=1, junit=junit, output="1 failed")


def errored_exec(message: str) -> SessionExec:
    """A session run with a collection or setup error.

    Args:
        message: pytest's error message.

    Returns:
        The run.
    """
    case = TestCaseResult(nodeid="test_bugproof_repro", outcome=TestOutcome.ERROR, message=message, details=message)
    junit = JunitReport(state=ReportState.OK, tests=[case], total=1, errors=1)
    return SessionExec(exit_code=2, junit=junit, output="1 error")


def passed_exec() -> SessionExec:
    """A session run where the test passed.

    Returns:
        The run.
    """
    case = TestCaseResult(nodeid="test_bugproof_repro::test_x", outcome=TestOutcome.PASSED)
    junit = JunitReport(state=ReportState.OK, tests=[case], total=1, passed=1)
    return SessionExec(exit_code=0, junit=junit, output="1 passed")


CHUNK_FAILURE = failed_exec(
    "AssertionError: BUGPROOF_ACTUAL=[[1, 2], [3, 4]]\nassert [[1, 2], [3, 4]] == [[1, 2], [3, 4], [5]]"
)
TOTAL_FAILURE = failed_exec("AssertionError: BUGPROOF_ACTUAL=6\nassert 6 == 7")
IMPORT_FAILURE = errored_exec("ModuleNotFoundError: No module named 'seeded.chunkz'")


class MemoryStore(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    hypotheses: list[HypothesisRecord] = Field(default_factory=list)
    summaries: list[AgentSummary] = Field(default_factory=list)
    verdicts: list[Verdict] = Field(default_factory=list)
    fixes: list[FixResult] = Field(default_factory=list)
    events: list[tuple[str, dict]] = Field(default_factory=list)


def memory_store(memory: MemoryStore) -> AgentStore:
    """An agent store that keeps everything in memory; seqs start after ten fake scan findings.

    Args:
        memory: Where to keep things.

    Returns:
        The store.
    """

    async def save_hypotheses(records: list[HypothesisRecord], summary: AgentSummary) -> dict[str, int]:
        seqs = {record.fingerprint: FIRST_AGENT_SEQ + index for index, record in enumerate(records)}
        memory.hypotheses = [
            record.model_copy(deep=True, update={"seq": seqs[record.fingerprint]}) for record in records
        ]
        memory.summaries.append(summary)
        return seqs

    async def save_verdict(verdict: Verdict) -> None:
        memory.verdicts.append(verdict)

    async def save_fix(fix: FixResult) -> None:
        memory.fixes.append(fix)

    async def save_summary(summary: AgentSummary) -> None:
        memory.summaries.append(summary)

    async def emit(event_type: str, data: dict) -> None:
        memory.events.append((str(event_type), data))

    return AgentStore(
        save_hypotheses=save_hypotheses,
        save_verdict=save_verdict,
        save_fix=save_fix,
        save_summary=save_summary,
        emit=emit,
    )


Runner = Callable[[dict[str, str], list[str], float], Awaitable[SessionExec | None]]
SuiteRunner = Callable[[dict[str, str]], Awaitable[SessionExec | None]]


async def no_suite(files: dict[str, str]) -> SessionExec | None:
    """A suite runner for tests that never fix anything.

    Args:
        files: Patched files.

    Raises:
        AssertionError: Always; the suite must not run.
    """
    raise AssertionError("the full suite ran in a test that does not fix")


def scripted_runner(outcomes: dict[str, SessionExec], calls: list[str]) -> Runner:
    """A repro runner that answers by test code, recording each code it ran.

    Args:
        outcomes: Result per exact test code.
        calls: Receives each code run.

    Returns:
        The runner.
    """

    async def run(files: dict[str, str], targets: list[str], timeout_s: float) -> SessionExec | None:
        code = next(iter(files.values()))
        calls.append(code)
        return outcomes[code]

    return run


def agent_settings(**overrides: Any) -> Settings:
    """LLM test settings plus small agent limits; the fixer is off unless a test turns it on, and Groq uses JSON
    actions unless a test turns native tools on (``native_settings``).

    Args:
        **overrides: Setting overrides.

    Returns:
        Settings.
    """
    return llm_settings(
        **{"agent_llm_concurrency": 1, "agent_fix_enabled": False, "llm_groq_native_tools": False, **overrides}
    )


def network_test_settings(tmp_path: Path, groq_key: str) -> Settings:
    """Settings for the real-Groq end-to-end test: small sandbox limits, Groq only, both Groq models.

    Args:
        tmp_path: Test folder; workspaces go under it.
        groq_key: Groq API key.

    Returns:
        Settings that never read the environment file.
    """
    return small_settings(
        tmp_path / "workspaces", groq_api_key=groq_key, llm_provider_order=("groq",), worker_poll_interval_s=0.2
    )


def seeded_map(settings: Settings) -> RepoMap:
    """Map of the seeded fixture.

    Args:
        settings: Application settings.

    Returns:
        The map.
    """
    return build_repo_map(SEEDED, settings)


def passing_baseline() -> SandboxReport:
    """Baseline where the fixture's own tests passed.

    Returns:
        The report.
    """
    return SandboxReport(status=BaselineStatus.PASSED, image_id="sha256:fake", container="fake", total=2, passed=2)


def build_context(
    script: dict[str, list],
    runner: Runner,
    memory: MemoryStore,
    settings: Settings | None = None,
    budget_limit: int = 200_000,
    suite: SuiteRunner = no_suite,
    baseline: SandboxReport | None = None,
) -> tuple[AgentContext, Any]:
    """Build an agent context on the seeded fixture with a scripted LLM, a scripted runner and an in-memory store.

    Args:
        script: Replies per host or ``host/model``.
        runner: Repro runner.
        memory: In-memory store.
        settings: Settings; ``agent_settings()`` when None.
        budget_limit: Token budget.
        suite: Full-suite runner (the fixer's second check).
        baseline: Baseline; ``passing_baseline()`` when None.

    Returns:
        The context and the fake LLM (for its requests and records).
    """
    settings = settings or agent_settings()
    fake = fake_llm(script, settings)
    ctx = AgentContext(
        settings=settings,
        runtime=fake.runtime,
        budget=RunBudget(run_id=None, limit=budget_limit),
        repo_dir=SEEDED,
        repo_map=seeded_map(settings),
        baseline=baseline or passing_baseline(),
        run_repro=runner,
        run_suite=suite,
        store=memory_store(memory),
        deadline=1e12,
        clock=lambda: 0.0,
    )
    return ctx, fake
