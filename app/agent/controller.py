import ast
import asyncio
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel

from app.agent.fixes import (
    compare_suite,
    parse_or_empty,
    prepare_patch,
    read_source,
    rebuild_applied,
    regression_text,
    repro_passes,
    root_name,
)
from app.agent.model import (
    ActualKind,
    AgentContext,
    AgentNode,
    AgentPhase,
    AgentState,
    AgentSummary,
    BugHypothesis,
    CitedEvidence,
    Condition,
    Evidence,
    EvidenceKind,
    FailureKind,
    FixerTurn,
    FixReason,
    FixResult,
    FixStatus,
    HunterTurn,
    HypothesisRecord,
    RejectReason,
    ReproCheck,
    StopReason,
    ToolAction,
    TriageResult,
    Verdict,
    VerifierTurn,
)
from app.agent.prompts import (
    ACTUAL_MARKER,
    FIX_RETRY_HEADER,
    FIXED_REPRO_FILE,
    FIXER_TASK,
    FORCE_FINAL,
    HUNTER_TASK,
    REPRO_FILE,
    RETRY_HEADER,
    TRIAGE_TASK,
    VERIFIER_TASK,
)
from app.agent.tools import (
    baseline_text,
    cap_text,
    findings_text,
    numbered,
    read_repo_text,
    run_tool,
)
from app.core.config import Settings, agent_hard_limit_s
from app.core.errors import AppError, ErrorCode
from app.llm.controller import complete_structured, estimate_prompt_tokens, system_prompt, wrap_untrusted
from app.llm.model import ChatMessage, LLMRequest, ModelTier, Role
from app.repomap.controller import build_module_index, render_repo_map
from app.repomap.model import FileOutline, RepoMap, Symbol
from app.runs.model import EventType, FindingStatus
from app.sandbox.model import ReportState, SessionExec, TestOutcome
from app.scanners.model import Severity

logger = logging.getLogger(__name__)

MAX_GRAPH_STEPS = 12
FIX_OUTPUT_CHARS = 1500
FIX_FEEDBACK_CHARS = 2500
UNRANKED = 1_000_000
BUDGET_STOPS = frozenset({StopReason.TOKEN_BUDGET, StopReason.LLM_CALL_LIMIT, StopReason.SANDBOX_UNUSABLE})
PROVEN = frozenset({FindingStatus.CONFIRMED, FindingStatus.FIXED})
FINGERPRINT_CHARS = 32
ASSISTANT_ECHO_CHARS = 2000
CITED_TEXT_CHARS = 300
OMITTED_TOOL_OUTPUT = "[earlier tool output omitted to save space]"
TRUNCATED = "\n[truncated]"
CONTEXT_LINES_BEFORE = 20
SEVERITY_RANK = {Severity.HIGH: 0, Severity.MEDIUM: 1, Severity.LOW: 2}
PYTEST_TESTS_FAILED = 1
BROKEN_TEST_EXCEPTIONS = frozenset(
    {"ImportError", "ModuleNotFoundError", "SyntaxError", "NameError", "IndentationError", "TabError"}
)
FORBIDDEN_PYTEST_ATTRIBUTES = frozenset({"fail", "skip", "skipif", "xfail", "importorskip"})
FORBIDDEN_EXIT_CALLS = frozenset({("sys", "exit"), ("os", "_exit")})
EXCEPTION_PATTERN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(?::|$)")
ACTUAL_PATTERN = re.compile(re.escape(ACTUAL_MARKER) + r"(.*)")
WHITESPACE = re.compile(r"\s+")

TRANSITIONS: tuple[tuple[AgentNode, Condition, AgentNode], ...] = (
    (AgentNode.HUNT, Condition.STOPPED, AgentNode.REPORT),
    (AgentNode.HUNT, Condition.NO_HYPOTHESES, AgentNode.REPORT),
    (AgentNode.HUNT, Condition.ALWAYS, AgentNode.TRIAGE),
    (AgentNode.TRIAGE, Condition.STOPPED, AgentNode.REPORT),
    (AgentNode.TRIAGE, Condition.ALWAYS, AgentNode.VERIFY),
    (AgentNode.VERIFY, Condition.NOTHING_TO_FIX, AgentNode.REPORT),
    (AgentNode.VERIFY, Condition.OUT_OF_BUDGET, AgentNode.REPORT),
    (AgentNode.VERIFY, Condition.ALWAYS, AgentNode.FIX),
    (AgentNode.FIX, Condition.ALWAYS, AgentNode.REPORT),
    (AgentNode.REPORT, Condition.ALWAYS, AgentNode.END),
)


def condition_holds(condition: Condition, state: AgentState) -> bool:
    """Evaluate one transition condition.

    Args:
        condition: Condition from the transition table.
        state: Current graph state.

    Returns:
        True when the condition holds.
    """
    if condition == Condition.STOPPED:
        return state.stop_reason is not None
    if condition == Condition.NO_HYPOTHESES:
        return not state.hypotheses
    if condition == Condition.NOTHING_TO_FIX:
        return not state.fix_enabled or not any(needs_fix(record) for record in state.hypotheses)
    if condition == Condition.OUT_OF_BUDGET:
        return state.stop_reason in BUDGET_STOPS
    return True


def needs_fix(record: HypothesisRecord) -> bool:
    """Tell whether a hypothesis is a confirmed bug the fixer has not handled yet.

    Args:
        record: Hypothesis record.

    Returns:
        True for a stored, confirmed finding with its repro test and no fix outcome.
    """
    return (
        record.status == FindingStatus.CONFIRMED
        and record.fix is None
        and record.repro_test is not None
        and record.seq is not None
    )


def next_node(state: AgentState) -> AgentNode:
    """Pick the next node from ``TRANSITIONS``: the first row for the current node whose condition holds.

    Args:
        state: State after the current node ran.

    Returns:
        The next node.

    Raises:
        ValueError: When no row matches (a broken table, a programming error).
    """
    for source, condition, target in TRANSITIONS:
        if source == state.node and condition_holds(condition, state):
            return target
    raise ValueError(f"no transition from {state.node.value}")


def normalize_claim(text: str) -> str:
    """Normalize a claim for de-duplication.

    Args:
        text: Claim text.

    Returns:
        Lower-case text with single spaces.
    """
    return WHITESPACE.sub(" ", text.strip().lower())


def hypothesis_fingerprint(hypothesis: BugHypothesis) -> str:
    """Identify a hypothesis by where it points and what it claims, so repeats collapse into one.

    Args:
        hypothesis: Hypothesis.

    Returns:
        32 hex characters, prefixed ``agent:`` so it never collides with scanner fingerprints.
    """
    key = "\n".join([hypothesis.file, hypothesis.function, normalize_claim(hypothesis.claim)])
    return "agent:" + hashlib.sha256(key.encode()).hexdigest()[:FINGERPRINT_CHARS]


def outline_for(repo_map: RepoMap, path: str) -> FileOutline | None:
    """Find a file's outline in the map.

    Args:
        repo_map: Repository map.
        path: Repository-relative path.

    Returns:
        The outline, or None when the map does not list the file.
    """
    return next((outline for outline in repo_map.files if outline.path == path), None)


def points_into_code(hypothesis: BugHypothesis, repo_map: RepoMap) -> bool:
    """Check that a hypothesis names a real line of non-test code the map knows.

    Args:
        hypothesis: Hypothesis.
        repo_map: Repository map.

    Returns:
        True when the file is a mapped non-test file and the line exists.
    """
    outline = outline_for(repo_map, hypothesis.file)
    return outline is not None and not outline.is_test and hypothesis.line <= outline.lines


def prepare_hypotheses(
    hypotheses: list[BugHypothesis], repo_map: RepoMap, limit: int
) -> tuple[list[HypothesisRecord], int]:
    """Drop hypotheses that point nowhere or repeat another, and cap the rest.

    Args:
        hypotheses: The hunter's answer, best first.
        repo_map: Repository map.
        limit: Most hypotheses kept.

    Returns:
        The kept records in the hunter's order and how many were dropped.
    """
    kept: list[HypothesisRecord] = []
    seen: set[str] = set()
    for hypothesis in hypotheses:
        fingerprint = hypothesis_fingerprint(hypothesis)
        if fingerprint in seen or not points_into_code(hypothesis, repo_map) or len(kept) >= limit:
            continue
        seen.add(fingerprint)
        kept.append(HypothesisRecord(hypothesis=hypothesis, fingerprint=fingerprint))
    return kept, len(hypotheses) - len(kept)


def hotspot_scores(repo_map: RepoMap) -> dict[str, float]:
    """Hotspot score per file, for ranking without the LLM.

    Args:
        repo_map: Repository map.

    Returns:
        Path to score.
    """
    return {hotspot.path: hotspot.score for hotspot in repo_map.hotspots}


def fallback_order(records: list[HypothesisRecord], repo_map: RepoMap) -> list[int]:
    """Rank hypotheses without the LLM: severity first, then the file's hotspot score, then the hunter's order.

    Args:
        records: Hypotheses.
        repo_map: Repository map.

    Returns:
        Indexes, best first.
    """
    scores = hotspot_scores(repo_map)
    return sorted(
        range(len(records)),
        key=lambda index: (
            SEVERITY_RANK[records[index].hypothesis.severity],
            -scores.get(records[index].hypothesis.file, 0.0),
            index,
        ),
    )


def triage_order(records: list[HypothesisRecord], result: TriageResult | None, repo_map: RepoMap) -> list[int]:
    """Rank hypotheses by the triage scores, falling back to ``fallback_order`` for ties and unscored ones.

    Args:
        records: Hypotheses.
        result: Triage answer, or None when triage did not run or failed.
        repo_map: Repository map.

    Returns:
        Every index exactly once, best first.
    """
    fallback = fallback_order(records, repo_map)
    if result is None:
        return fallback
    scores: dict[int, int] = {}
    for item in result.ranking:
        if 0 <= item.index < len(records):
            scores.setdefault(item.index, item.score)
    position = {index: rank for rank, index in enumerate(fallback)}
    return sorted(range(len(records)), key=lambda index: (-scores.get(index, -1), position[index]))


def select_for_verification(records: list[HypothesisRecord], order: list[int], limit: int) -> None:
    """Store each record's rank and mark the best ``limit`` for verification.

    Args:
        records: Hypotheses (changed in place).
        order: Indexes, best first.
        limit: Most hypotheses verified.
    """
    for rank, index in enumerate(order, start=1):
        records[index].rank = rank
        records[index].selected = rank <= limit


def check_evidence(ctx: AgentContext, evidence: list[Evidence]) -> list[CitedEvidence] | None:
    """Check every cited ``file:line`` exists and is not blank, and keep the repository's own text (blocking).

    Args:
        ctx: Agent context.
        evidence: The hypothesis's evidence.

    Returns:
        The evidence with the cited text, or None when any citation is missing, out of range or blank.
    """
    cited: list[CitedEvidence] = []
    for item in evidence:
        if item.kind == EvidenceKind.LANGUAGE_RULE:
            cited.append(CitedEvidence(**item.model_dump()))
            continue
        if item.file is None or item.line is None:
            return None
        lines = read_repo_text(ctx.repo_dir, item.file, ctx.settings)
        if isinstance(lines, str) or item.line > len(lines) or not lines[item.line - 1].strip():
            return None
        cited.append(CitedEvidence(**item.model_dump(), cited_text=lines[item.line - 1].strip()[:CITED_TEXT_CHARS]))
    return cited


def module_names(repo_map: RepoMap) -> dict[str, str]:
    """Map each non-test file to the module name a test imports it by.

    Args:
        repo_map: Repository map.

    Returns:
        Path to dotted module name.
    """
    paths = sorted(outline.path for outline in repo_map.files if not outline.is_test)
    by_path: dict[str, str] = {}
    for name, path in build_module_index(paths).items():
        by_path.setdefault(path, name)
    return by_path


def imported_modules(tree: ast.Module) -> set[str]:
    """List the absolute modules a test file imports.

    Args:
        tree: Parsed test file.

    Returns:
        Dotted module names.
    """
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
    return found


def forbidden_constructs(tree: ast.Module) -> list[str]:
    """Find constructs that make a test fail or skip without the code under test doing anything wrong.

    Args:
        tree: Parsed test file.

    Returns:
        Descriptions of what was found.
    """
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_PYTEST_ATTRIBUTES and root_name(node) == "pytest":
            problems.append(f"pytest.{node.attr} is not allowed")
        elif isinstance(node, ast.Attribute) and (root_name(node), node.attr) in FORBIDDEN_EXIT_CALLS:
            problems.append(f"{root_name(node)}.{node.attr} is not allowed")
        elif isinstance(node, ast.Assert) and isinstance(node.test, ast.Constant) and not node.test.value:
            problems.append("an assert on a constant false value is not allowed")
        elif isinstance(node, ast.Raise) and node.exc is not None:
            target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if isinstance(target, ast.Name) and target.id == "AssertionError":
                problems.append("raising AssertionError directly is not allowed")
    return problems


def static_problems(code: str, hypothesis: BugHypothesis, repo_map: RepoMap, settings: Settings) -> list[str]:
    """Check a generated repro test before it runs: size, syntax, test count, imports and forbidden constructs.

    Args:
        code: Test file text.
        hypothesis: The hypothesis it should prove.
        repo_map: Repository map.
        settings: Application settings (``agent_repro_max_chars``, ``agent_max_test_functions``).

    Returns:
        Problems found; empty when the test may run.
    """
    if len(code) > settings.agent_repro_max_chars:
        return [f"the file is longer than {settings.agent_repro_max_chars} characters"]
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"syntax error on line {exc.lineno}: {exc.msg}"]
    problems: list[str] = []
    tests = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test")
    ]
    if not tests:
        problems.append("no top-level test function")
    if len(tests) > settings.agent_max_test_functions:
        problems.append(f"more than {settings.agent_max_test_functions} test functions")
    packages = {name.split(".")[0] for name in module_names(repo_map).values()}
    if not any(name.split(".")[0] in packages for name in imported_modules(tree)):
        problems.append("the test does not import any module of the repository")
    problems += forbidden_constructs(tree)
    if (
        hypothesis.predicted_actual.kind == ActualKind.RETURNS
        and ACTUAL_MARKER not in code
        and "pytest.raises" not in code
    ):
        problems.append(f"the assert message must show the actual value as {ACTUAL_MARKER}{{actual!r}}")
    return problems


def failure_kind(message: str | None) -> tuple[FailureKind, str | None]:
    """Classify a failed test from pytest's one-line failure message.

    Args:
        message: The JUnit ``failure`` message (pytest's short exception text).

    Returns:
        The kind and, for exceptions, the exception class name without its module.
    """
    first = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    if first.startswith("assert ") or first == "AssertionError" or first.startswith("AssertionError:"):
        return FailureKind.ASSERTION, "AssertionError"
    if first.startswith("Failed: DID NOT RAISE"):
        return FailureKind.DID_NOT_RAISE, None
    if first.startswith("Failed: Timeout"):
        return FailureKind.TIMEOUT, None
    if first.startswith("Failed:"):
        return FailureKind.PYTEST_FAILED, None
    match = EXCEPTION_PATTERN.match(first)
    if match is None:
        return FailureKind.UNKNOWN, None
    name = match.group(1).rsplit(".", 1)[-1]
    if name in BROKEN_TEST_EXCEPTIONS:
        return FailureKind.BROKEN_TEST, name
    return FailureKind.EXCEPTION, name


def extract_actual(message: str | None, details: str | None) -> str | None:
    """Read the value the test printed with the ``BUGPROOF_ACTUAL=`` marker.

    The message is pytest's exception text; in the traceback only ``E`` lines are read, because the source line
    of the assert holds the marker's f-string, not the value.

    Args:
        message: Failure message.
        details: Failure traceback.

    Returns:
        The printed repr, or None when the marker is missing.
    """
    candidates = (message or "").splitlines()
    candidates += [line.strip()[1:] for line in (details or "").splitlines() if line.strip().startswith("E ")]
    for line in candidates:
        match = ACTUAL_PATTERN.search(line)
        if match and not match.group(1).startswith("{"):
            return match.group(1).strip()
    return None


def same_value(left: str, right: str) -> bool:
    """Compare two reprs: as Python literals when both parse, else as text with whitespace collapsed.

    Args:
        left: One repr.
        right: The other.

    Returns:
        True when they show the same value.
    """
    try:
        return ast.literal_eval(left.strip()) == ast.literal_eval(right.strip())
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return WHITESPACE.sub("", left) == WHITESPACE.sub("", right)


def judge_case(message: str | None, details: str | None, hypothesis: BugHypothesis) -> ReproCheck:
    """Decide whether one failed test failed for the predicted reason.

    Args:
        message: Failure message.
        details: Failure traceback.
        hypothesis: The hypothesis being verified.

    Returns:
        A check that is confirmed only when the failure shows the predicted actual behavior.
    """
    kind, exception = failure_kind(message)
    predicted = hypothesis.predicted_actual
    if kind == FailureKind.TIMEOUT:
        return ReproCheck(kind=kind, reason=RejectReason.TIMEOUT)
    if kind == FailureKind.BROKEN_TEST:
        return ReproCheck(kind=kind, exception=exception, reason=RejectReason.COLLECTION_ERROR)
    if predicted.kind == ActualKind.RAISES:
        raised = kind in (FailureKind.EXCEPTION, FailureKind.ASSERTION) and exception == predicted.value.strip()
        if raised and extract_actual(message, details) is None:
            return ReproCheck(kind=kind, exception=exception, actual=exception, confirmed=True)
        return ReproCheck(kind=kind, exception=exception, reason=RejectReason.UNEXPECTED_FAILURE)
    if kind == FailureKind.DID_NOT_RAISE:
        return ReproCheck(kind=kind, actual="no exception raised", confirmed=True)
    if kind == FailureKind.ASSERTION:
        actual = extract_actual(message, details)
        if actual is not None and same_value(actual, predicted.value):
            return ReproCheck(kind=kind, actual=actual, confirmed=True)
        return ReproCheck(kind=kind, actual=actual, reason=RejectReason.UNEXPECTED_FAILURE)
    return ReproCheck(kind=kind, exception=exception, reason=RejectReason.UNEXPECTED_FAILURE)


def judge_repro(result: SessionExec, hypothesis: BugHypothesis) -> ReproCheck:
    """Decide whether a repro run proves the hypothesis.

    Confirmed only when pytest ran, every collected test either passed or failed in its call phase (no setup or
    collection errors), at least one failed, and every failure shows the predicted actual behavior.

    Args:
        result: The session run.
        hypothesis: The hypothesis being verified.

    Returns:
        The check.
    """
    if result.timed_out:
        return ReproCheck(kind=FailureKind.TIMEOUT, reason=RejectReason.TIMEOUT)
    junit = result.junit
    if junit.state != ReportState.OK or junit.total == 0:
        return ReproCheck(kind=FailureKind.BROKEN_TEST, reason=RejectReason.COLLECTION_ERROR)
    if junit.errors:
        return ReproCheck(kind=FailureKind.BROKEN_TEST, reason=RejectReason.COLLECTION_ERROR)
    if junit.failed == 0:
        return ReproCheck(kind=FailureKind.UNKNOWN, reason=RejectReason.PASSES)
    if result.exit_code != PYTEST_TESTS_FAILED:
        return ReproCheck(kind=FailureKind.BROKEN_TEST, reason=RejectReason.COLLECTION_ERROR)
    checks = [
        judge_case(case.message, case.details, hypothesis) for case in junit.tests if case.outcome == TestOutcome.FAILED
    ]
    rejected = next((check for check in checks if not check.confirmed), None)
    return rejected or checks[0]


def same_proof(first: ReproCheck, second: ReproCheck) -> bool:
    """Tell whether a second run reproduced the same confirmed failure (the flake guard).

    Args:
        first: First run's check.
        second: Second run's check.

    Returns:
        True when both are confirmed with the same kind and the same actual value.
    """
    if not (first.confirmed and second.confirmed and first.kind == second.kind):
        return False
    if first.actual is None or second.actual is None:
        return first.actual == second.actual
    return same_value(first.actual, second.actual)


def failure_text(result: SessionExec, settings: Settings) -> str:
    """Pick what to show the verifier and store: the failing tests' messages and tracebacks, else the output tail.

    Args:
        result: Session run.
        settings: Application settings (``agent_output_max_chars``).

    Returns:
        Capped text.
    """
    parts = [
        f"{case.outcome.value} {case.nodeid}\n{case.details or case.message or ''}"
        for case in result.junit.tests
        if case.outcome in (TestOutcome.FAILED, TestOutcome.ERROR)
    ]
    text = "\n\n".join(parts) if parts else result.output[-settings.agent_output_max_chars :]
    if result.timed_out:
        text = "the test run timed out\n" + text
    return cap_text(text, settings.agent_output_max_chars)


def symbol_at(symbols: list[Symbol], line: int) -> Symbol | None:
    """Find the innermost function or class that contains a line.

    Args:
        symbols: Outline symbols.
        line: Line number.

    Returns:
        The innermost symbol, or None.
    """
    for symbol in symbols:
        if symbol.line <= line <= symbol.end_line:
            return symbol_at(symbol.children, line) or symbol
    return None


def code_excerpt(ctx: AgentContext, hypothesis: BugHypothesis) -> str:
    """Show the code around a hypothesis: its enclosing function, capped (blocking).

    Args:
        ctx: Agent context.
        hypothesis: Hypothesis.

    Returns:
        Numbered lines, or an error text.
    """
    lines = read_repo_text(ctx.repo_dir, hypothesis.file, ctx.settings)
    if isinstance(lines, str):
        return lines
    outline = outline_for(ctx.repo_map, hypothesis.file)
    symbol = symbol_at(outline.symbols, hypothesis.line) if outline else None
    start = symbol.line if symbol else max(1, hypothesis.line - CONTEXT_LINES_BEFORE)
    end = min(symbol.end_line if symbol else hypothesis.line + CONTEXT_LINES_BEFORE, len(lines))
    end = min(end, start + ctx.settings.agent_context_max_lines - 1)
    return f"{hypothesis.file} lines {start}-{end}:\n{numbered(lines[start - 1 : end], start)}"


def stop_reason(ctx: AgentContext, state: AgentState) -> StopReason | None:
    """Tell whether the agent must stop before another LLM call.

    Args:
        ctx: Agent context.
        state: Graph state.

    Returns:
        Why to stop, or None to go on.
    """
    if state.stop_reason is not None:
        return state.stop_reason
    if ctx.clock() >= ctx.deadline:
        return StopReason.DEADLINE
    if state.llm_calls >= ctx.settings.agent_max_llm_calls:
        return StopReason.LLM_CALL_LIMIT
    remaining = ctx.budget.limit - ctx.budget.used - ctx.budget.reserved
    if remaining < ctx.settings.agent_min_call_tokens:
        return StopReason.TOKEN_BUDGET
    return None


def prompt_tokens(messages: list[ChatMessage], schema: dict[str, Any], settings: Settings) -> int:
    """Estimate the prompt of a structured call the way the LLM layer does.

    Args:
        messages: Messages.
        schema: Response JSON schema.
        settings: Application settings.

    Returns:
        Estimated tokens.
    """
    request = LLMRequest(step="estimate", messages=messages, response_schema=schema)
    return estimate_prompt_tokens(request, settings.llm_chars_per_token)


def shorten(message: ChatMessage, over_tokens: int, settings: Settings) -> ChatMessage:
    """Cut a message by roughly the given number of tokens.

    Args:
        message: Message to cut.
        over_tokens: Tokens to remove.
        settings: Application settings (``llm_chars_per_token``).

    Returns:
        The shortened message.
    """
    keep = max(200, len(message.content) - int((over_tokens + 50) * settings.llm_chars_per_token))
    return ChatMessage(role=message.role, content=message.content[:keep] + TRUNCATED)


def fit_messages(messages: list[ChatMessage], schema: dict[str, Any], settings: Settings) -> list[ChatMessage]:
    """Keep a tool loop's prompt under ``llm_max_prompt_tokens``.

    Older tool outputs are replaced by a note first, then the newest message is cut, then the opening context.

    Args:
        messages: System, context, then assistant and tool-output pairs.
        schema: Response JSON schema.
        settings: Application settings.

    Returns:
        Messages that fit, as far as cutting text can make them fit.
    """
    limit = settings.llm_max_prompt_tokens
    if prompt_tokens(messages, schema, settings) <= limit:
        return messages
    last = len(messages) - 1
    fitted = [
        ChatMessage(role=Role.USER, content=OMITTED_TOOL_OUTPUT)
        if 2 <= index < last and message.role == Role.USER
        else message
        for index, message in enumerate(messages)
    ]
    for index in (last, 1):
        over = prompt_tokens(fitted, schema, settings) - limit
        if over <= 0:
            break
        fitted[index] = shorten(fitted[index], over, settings)
    return fitted


async def ask[T: BaseModel](
    ctx: AgentContext, state: AgentState, step: str, tier: ModelTier, messages: list[ChatMessage], schema: type[T]
) -> tuple[T | None, str | None]:
    """Make one structured LLM call within the run's limits.

    Args:
        ctx: Agent context.
        state: Graph state (its call count grows; a spent budget sets ``stop_reason``).
        step: Step name recorded in ``llm_calls``.
        tier: Model tier.
        messages: Messages.
        schema: Expected answer.

    Returns:
        ``(answer, None)``, or ``(None, problem)`` where problem is ``invalid_output`` or ``prompt_too_large``, or
        ``(None, None)`` when the agent must stop.

    Raises:
        AppError: LLM_UNAVAILABLE when no model answered (the job retries later).
    """
    reason = stop_reason(ctx, state)
    if reason is not None:
        state.stop_reason = reason
        return None, None
    json_schema = schema.model_json_schema()
    request = LLMRequest(
        step=step, tier=tier, messages=fit_messages(messages, json_schema, ctx.settings), response_schema_name=step
    )
    state.llm_calls += 1
    try:
        answer, _ = await complete_structured(ctx.runtime, request, schema, ctx.budget)
    except AppError as exc:
        if exc.code == ErrorCode.LLM_BUDGET_EXCEEDED and exc.details.get("reason") == "prompt_too_large":
            return None, "prompt_too_large"
        if exc.code == ErrorCode.LLM_BUDGET_EXCEEDED:
            state.stop_reason = StopReason.TOKEN_BUDGET
            return None, None
        if exc.code == ErrorCode.LLM_INVALID_OUTPUT:
            return None, "invalid_output"
        raise
    return answer, None


async def tool_loop[T: HunterTurn | VerifierTurn | FixerTurn](
    ctx: AgentContext,
    state: AgentState,
    step: str,
    system: str,
    context: str,
    schema: type[T],
    max_tool_calls: int,
) -> tuple[T | None, str | None]:
    """Let the model call read-only tools until it gives its final answer or runs out of tool calls.

    Args:
        ctx: Agent context.
        state: Graph state.
        step: Step name.
        system: Task instructions.
        context: Opening user message.
        schema: Turn schema.
        max_tool_calls: Tool calls allowed before the answer.

    Returns:
        ``(final turn, None)`` or ``(None, problem)`` as in ``ask``; ``no_final_answer`` when the model kept
        calling tools.
    """
    note = FORCE_FINAL if max_tool_calls == 0 else f"Tool calls left: {max_tool_calls}."
    messages = [
        ChatMessage(role=Role.SYSTEM, content=system_prompt(system)),
        ChatMessage(role=Role.USER, content=f"{context}\n\n{note}"),
    ]
    for used in range(max_tool_calls + 1):
        turn, problem = await ask(ctx, state, step, ModelTier.MAIN, messages, schema)
        if turn is None:
            return None, problem
        if turn.action == ToolAction.FINAL:
            return turn, None
        if used == max_tool_calls:
            return None, "no_final_answer"
        output = await asyncio.to_thread(
            run_tool,
            turn.action,
            turn.path,
            turn.start_line,
            turn.end_line,
            turn.query,
            ctx.repo_dir,
            ctx.repo_map,
            ctx.scan_findings,
            ctx.baseline,
            ctx.settings,
        )
        left = max_tool_calls - used - 1
        note = FORCE_FINAL if left == 0 else f"Tool calls left: {left}."
        messages += [
            ChatMessage(role=Role.ASSISTANT, content=turn.model_dump_json(exclude_none=True)[:ASSISTANT_ECHO_CHARS]),
            ChatMessage(role=Role.USER, content=f"{wrap_untrusted(output, f'tool:{turn.action.value}')}\n\n{note}"),
        ]
    return None, "no_final_answer"


def hunter_context(ctx: AgentContext) -> str:
    """Build the hunter's opening message: map, scan leads and baseline, each marked untrusted.

    Args:
        ctx: Agent context.

    Returns:
        Message text.
    """
    settings = ctx.settings
    rendered = render_repo_map(ctx.repo_map, settings.agent_hunt_map_tokens, settings).text
    leads = findings_text(ctx.scan_findings, settings.agent_hunt_max_findings)
    baseline = baseline_text(ctx.baseline, settings.agent_hunt_max_failing_tests)
    return "\n\n".join(
        [
            "Repository map:\n" + wrap_untrusted(rendered, "repo_map"),
            "Static scan leads (unverified, numbered by seq):\n" + wrap_untrusted(leads, "scan"),
            "The repository's own test run:\n" + wrap_untrusted(baseline, "baseline"),
        ]
    )


async def hunt_node(ctx: AgentContext, state: AgentState) -> AgentState:
    """Node ``hunt``: the hunter reads the map, leads and baseline, may call tools, and lists hypotheses.

    Args:
        ctx: Agent context.
        state: Graph state.

    Returns:
        The state with the kept hypotheses (none when the hunter stopped, failed or found nothing).
    """
    system = HUNTER_TASK.format(max_hypotheses=ctx.settings.agent_max_hypotheses)
    turn, problem = await tool_loop(
        ctx, state, "hunt", system, hunter_context(ctx), HunterTurn, ctx.settings.agent_hunt_max_tool_calls
    )
    if turn is None:
        logger.info("agent_hunt_without_answer", extra={"problem": problem, "stop_reason": state.stop_reason})
        return state
    state.hypotheses, state.dropped = prepare_hypotheses(
        turn.hypotheses or [], ctx.repo_map, ctx.settings.agent_max_hypotheses
    )
    return state


def triage_context(records: list[HypothesisRecord]) -> str:
    """Build the triage message: each hypothesis compactly, by index.

    Args:
        records: Hypotheses.

    Returns:
        Message text, marked untrusted because the hunter read untrusted code.
    """
    lines = [
        f"[{index}] {record.hypothesis.file}:{record.hypothesis.line} {record.hypothesis.function}: "
        f"{record.hypothesis.claim} Expected: {record.hypothesis.expected} "
        f"Predicted actual: {record.hypothesis.predicted_actual.kind.value} {record.hypothesis.predicted_actual.value}. "
        f"Evidence: {', '.join(item.kind.value for item in record.hypothesis.evidence)}."
        for index, record in enumerate(records)
    ]
    return "Hypotheses:\n" + wrap_untrusted("\n".join(lines), "hypotheses")


async def triage_node(ctx: AgentContext, state: AgentState) -> AgentState:
    """Node ``triage``: rank hypotheses (small model when there are more than can be verified), select the best,
    and store them all as unverified agent findings (the checkpoint a retried attempt resumes from).

    Args:
        ctx: Agent context.
        state: Graph state.

    Returns:
        The state with ranks, selections and stored ``seq`` numbers.
    """
    limit = ctx.settings.agent_max_verify
    result: TriageResult | None = None
    if len(state.hypotheses) > limit:
        messages = [
            ChatMessage(role=Role.SYSTEM, content=system_prompt(TRIAGE_TASK)),
            ChatMessage(role=Role.USER, content=triage_context(state.hypotheses)),
        ]
        result, _ = await ask(ctx, state, "triage", ModelTier.SMALL, messages, TriageResult)
    select_for_verification(state.hypotheses, triage_order(state.hypotheses, result, ctx.repo_map), limit)
    seqs = await ctx.store.save_hypotheses(state.hypotheses, summarize(ctx, state, AgentPhase.VERIFY))
    for record in state.hypotheses:
        record.seq = seqs.get(record.fingerprint)
    return state


def verifier_context(ctx: AgentContext, record: HypothesisRecord, feedback: str | None) -> str:
    """Build the verifier's opening message (blocking: reads the code excerpt).

    Args:
        ctx: Agent context.
        record: Hypothesis to prove.
        feedback: What went wrong with the previous test, if any.

    Returns:
        Message text.
    """
    hypothesis = record.hypothesis
    module = module_names(ctx.repo_map).get(hypothesis.file, "?")
    parts = [
        "Hypothesis:\n" + wrap_untrusted(hypothesis.model_dump_json(indent=1), "hypothesis"),
        f"Import the code under test from module: {module}",
        "Code:\n" + wrap_untrusted(code_excerpt(ctx, hypothesis), hypothesis.file),
    ]
    if feedback:
        parts.append(f"{RETRY_HEADER}\n{wrap_untrusted(feedback, 'previous_attempt')}")
    return "\n\n".join(parts)


async def run_and_judge(ctx: AgentContext, code: str, hypothesis: BugHypothesis) -> tuple[ReproCheck, SessionExec]:
    """Run a repro test once in the session and judge it.

    Args:
        ctx: Agent context.
        code: Test file.
        hypothesis: Hypothesis.

    Returns:
        The check and the run.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when the session can no longer be used (caught by the caller).
    """
    result = await ctx.run_repro({REPRO_FILE: code}, [REPRO_FILE], ctx.settings.session_exec_timeout_s)
    if result is None:
        raise AppError(ErrorCode.SANDBOX_UNAVAILABLE, "Sandbox session unusable", {"reason": "session_unusable"})
    if result.tampered:
        return ReproCheck(kind=FailureKind.UNKNOWN, reason=RejectReason.ENV_TAMPERED), result
    return judge_repro(result, hypothesis), result


async def prove(ctx: AgentContext, state: AgentState, record: HypothesisRecord) -> Verdict | None:
    """Try to prove one hypothesis with a failing test, with one retry that sees the failure.

    Args:
        ctx: Agent context.
        state: Graph state.
        record: Selected, unverified hypothesis with a ``seq``.

    Returns:
        The verdict, or None when the agent stopped before deciding (the finding stays unverified).
    """
    settings = ctx.settings
    seq = record.seq or 0
    cited = await asyncio.to_thread(check_evidence, ctx, record.hypothesis.evidence)
    if cited is None:
        return Verdict(seq=seq, status=FindingStatus.REJECTED, reason=RejectReason.EVIDENCE_INVALID)
    feedback: str | None = None
    verdict = Verdict(seq=seq, status=FindingStatus.REJECTED, reason=RejectReason.INVALID_OUTPUT, evidence=cited)
    for attempt in range(1, settings.agent_verify_attempts + 1):
        context = await asyncio.to_thread(verifier_context, ctx, record, feedback)
        system = VERIFIER_TASK.format(
            max_tests=settings.agent_max_test_functions, max_chars=settings.agent_repro_max_chars
        )
        turn, _ = await tool_loop(
            ctx, state, "verify", system, context, VerifierTurn, settings.agent_verify_max_tool_calls
        )
        if turn is None or turn.repro is None:
            if state.stop_reason is not None:
                return None
            verdict = verdict.model_copy(update={"attempts": attempt, "reason": RejectReason.INVALID_OUTPUT})
            continue
        code = turn.repro.code
        verdict = verdict.model_copy(update={"attempts": attempt, "repro_test": code})
        problems = static_problems(code, record.hypothesis, ctx.repo_map, settings)
        if problems:
            feedback = "The test was not run: " + "; ".join(problems)
            verdict = verdict.model_copy(update={"reason": RejectReason.STATIC_CHECK, "verify_output": feedback})
            continue
        if ctx.clock() >= ctx.deadline:
            state.stop_reason = StopReason.DEADLINE
            return None
        check, result = await run_and_judge(ctx, code, record.hypothesis)
        output = failure_text(result, settings)
        verdict = verdict.model_copy(update={"reason": check.reason, "verify_output": output, "failure": check})
        if check.reason == RejectReason.ENV_TAMPERED:
            return verdict
        if check.confirmed:
            again, _ = await run_and_judge(ctx, code, record.hypothesis)
            if same_proof(check, again):
                return verdict.model_copy(update={"status": FindingStatus.CONFIRMED, "reason": None})
            reason = again.reason if again.reason == RejectReason.ENV_TAMPERED else RejectReason.FLAKY
            return verdict.model_copy(update={"reason": reason})
        feedback = f"Result: {check.reason.value if check.reason else 'not proven'}.\n{output}"
    return verdict


async def verify_record(
    ctx: AgentContext, state: AgentState, record: HypothesisRecord, gate: asyncio.Semaphore
) -> None:
    """Prove one hypothesis under the concurrency gate and store the verdict.

    Args:
        ctx: Agent context.
        state: Graph state.
        record: Hypothesis.
        gate: Bounds how many hypotheses are worked on at once.
    """
    async with gate:
        if stop_reason(ctx, state) is not None:
            state.stop_reason = stop_reason(ctx, state)
            return
        try:
            verdict = await prove(ctx, state, record)
        except AppError as exc:
            if exc.code != ErrorCode.SANDBOX_UNAVAILABLE or exc.details.get("reason") != "session_unusable":
                raise
            state.stop_reason = StopReason.SANDBOX_UNUSABLE
            return
        if verdict is None:
            return
        record.status = verdict.status
        record.reason = verdict.reason
        record.repro_test = verdict.repro_test
        record.verify_output = verdict.verify_output
        await ctx.store.save_verdict(verdict)
        logger.info(
            "agent_verdict",
            extra={
                "seq": verdict.seq,
                "status": verdict.status.value,
                "reason": verdict.reason,
                "attempts": verdict.attempts,
            },
        )


async def verify_node(ctx: AgentContext, state: AgentState) -> AgentState:
    """Node ``verify``: prove the selected hypotheses in parallel, bounded by ``agent_llm_concurrency``.

    Test runs are serialized by the session itself; only LLM work overlaps.

    Args:
        ctx: Agent context.
        state: Graph state.

    Returns:
        The state with verdicts.

    Raises:
        AppError: The first non-sandbox error of any hypothesis (for example LLM_UNAVAILABLE).
    """
    gate = asyncio.Semaphore(ctx.settings.agent_llm_concurrency)
    pending = [
        record
        for record in state.hypotheses
        if record.selected and record.status == FindingStatus.UNVERIFIED and record.seq is not None
    ]
    try:
        async with asyncio.TaskGroup() as group:
            for record in pending:
                group.create_task(verify_record(ctx, state, record, gate))
    except* AppError as errors:
        raise errors.exceptions[0] from None
    return state


def summarize(ctx: AgentContext, state: AgentState, phase: AgentPhase) -> AgentSummary:
    """Count where the agent stands.

    Args:
        ctx: Agent context.
        state: Graph state.
        phase: Phase to record.

    Returns:
        The summary.
    """
    selected = [record for record in state.hypotheses if record.selected]
    statuses = [record.status for record in selected]
    fixes = [record.fix for record in selected if record.fix is not None]
    return AgentSummary(
        phase=phase,
        stop_reason=state.stop_reason,
        hypotheses=len(state.hypotheses),
        dropped=state.dropped,
        selected=len(statuses),
        confirmed=sum(status in PROVEN for status in statuses),
        rejected=statuses.count(FindingStatus.REJECTED),
        unverified=statuses.count(FindingStatus.UNVERIFIED),
        fixed=statuses.count(FindingStatus.FIXED),
        fix_failed=sum(fix.status == FixStatus.FAILED for fix in fixes),
        fix_flagged=sum(fix.status == FixStatus.FIXED and bool(fix.warnings) for fix in fixes),
        fix_stop_reason=state.fix_stop_reason,
        llm_calls=state.llm_calls,
        tokens_used=ctx.budget.used,
    )


def function_span(text: str, qualified: str) -> tuple[int, int] | None:
    """Find the lines of a function or method in the current text of a file, by its qualified name.

    Args:
        text: File text (earlier fixes may have moved its lines).
        qualified: Name like ``chunk`` or ``Signer.sign``.

    Returns:
        First line (decorators included) and last line, or None when the name is not found.
    """
    body: list[ast.stmt] = parse_or_empty(text).body
    found: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None = None
    for part in qualified.split("."):
        found = next(
            (
                node
                for node in body
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name == part
            ),
            None,
        )
        if found is None:
            return None
        body = found.body
    if found is None or found.end_lineno is None:
        return None
    return min([found.lineno, *(item.lineno for item in found.decorator_list)]), found.end_lineno


def current_excerpt(text: str, hypothesis: BugHypothesis, max_lines: int) -> str:
    """Show the code to fix as plain text (no line numbers, so it can be copied into a search text).

    Args:
        text: Current file text.
        hypothesis: The confirmed hypothesis.
        max_lines: Most lines shown.

    Returns:
        A header with the line range, then the lines.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    span = function_span(text, hypothesis.function)
    start, end = span or (max(1, hypothesis.line - CONTEXT_LINES_BEFORE), hypothesis.line + CONTEXT_LINES_BEFORE)
    if end - start + 1 > max_lines:
        start = max(start, min(hypothesis.line - max_lines // 2, end - max_lines + 1))
    end = min(end, start + max_lines - 1, len(lines))
    return f"{hypothesis.file} lines {start}-{end} (current code):\n" + "\n".join(lines[start - 1 : end])


def fixer_context(ctx: AgentContext, record: HypothesisRecord, applied: dict[str, str], feedback: str | None) -> str:
    """Build the fixer's opening message (blocking: reads the file to fix).

    Args:
        ctx: Agent context.
        record: Confirmed hypothesis with its repro test.
        applied: Files changed by earlier accepted fixes.
        feedback: What went wrong with the previous patch, if any.

    Returns:
        Message text; every part that came from the repository or an earlier model answer is marked untrusted.
    """
    hypothesis = record.hypothesis
    text = applied.get(hypothesis.file)
    if text is None:
        text = read_source(ctx.repo_dir, hypothesis.file, ctx.settings) or ""
    excerpt = current_excerpt(text, hypothesis, ctx.settings.agent_context_max_lines)
    parts = [
        "Confirmed bug:\n" + wrap_untrusted(hypothesis.model_dump_json(indent=1), "hypothesis"),
        "Code to fix:\n" + wrap_untrusted(excerpt, hypothesis.file),
        f"Failing test ({REPRO_FILE}; it must pass after your patch and cannot be changed):\n"
        + wrap_untrusted(record.repro_test or "", "repro_test"),
        "How it fails now:\n" + wrap_untrusted(cap_text(record.verify_output or "", FIX_OUTPUT_CHARS), "repro_output"),
    ]
    if applied:
        parts.append("Files already changed by earlier fixes (shown as changed): " + ", ".join(sorted(applied)))
    if feedback:
        parts.append(
            f"{FIX_RETRY_HEADER}\n{wrap_untrusted(cap_text(feedback, FIX_FEEDBACK_CHARS), 'previous_attempt')}"
        )
    return "\n\n".join(parts)


def fix_stopped(result: FixResult) -> tuple[FixResult, dict[str, str]] | None:
    """Close a fix that the agent had to stop: nothing when no attempt ran, else a failure marked ``stopped``.

    Args:
        result: The fix so far.

    Returns:
        The outcome to store (with no changed files), or None.
    """
    if result.attempts == 0:
        return None
    return result.model_copy(update={"status": FixStatus.FAILED, "reason": FixReason.STOPPED}), {}


async def run_fix_exec(ctx: AgentContext, files: dict[str, str], targets: list[str] | None) -> SessionExec:
    """Run the repro tests (``targets``) or the full suite (None) in the session with the patched files.

    Args:
        ctx: Agent context.
        files: Files to write first.
        targets: Repro test files, or None for the full suite.

    Returns:
        The run.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when the session can no longer be used (caught by the fix node).
    """
    if targets is None:
        result = await ctx.run_suite(files)
    else:
        result = await ctx.run_repro(files, targets, ctx.settings.session_exec_timeout_s)
    if result is None:
        raise AppError(ErrorCode.SANDBOX_UNAVAILABLE, "Sandbox session unusable", {"reason": "session_unusable"})
    return result


async def fix_record(
    ctx: AgentContext,
    state: AgentState,
    record: HypothesisRecord,
    applied: dict[str, str],
    fixed_repros: dict[str, str],
) -> tuple[FixResult, dict[str, str]] | None:
    """Try to fix one confirmed bug: patch, then its repro and the earlier fixed repros must pass, then the full
    suite must not regress against the baseline. Each failed attempt is shown to the next one.

    Args:
        ctx: Agent context.
        state: Graph state.
        record: Confirmed hypothesis with its repro test.
        applied: Files changed by earlier accepted fixes (read only here).
        fixed_repros: Repro tests of earlier fixed bugs, by file name; they must keep passing.

    Returns:
        The outcome and, when fixed, the changed files; None when the agent stopped before any attempt.
    """
    settings = ctx.settings
    seq = record.seq or 0
    system = FIXER_TASK.format(
        max_edits=settings.agent_fix_max_edits,
        max_files=settings.agent_fix_max_files,
        max_lines=settings.agent_fix_max_diff_lines,
    )
    result = FixResult(seq=seq, status=FixStatus.FAILED, reason=FixReason.INVALID_OUTPUT)
    feedback: str | None = None
    for attempt in range(1, settings.agent_fix_attempts + 1):
        context = await asyncio.to_thread(fixer_context, ctx, record, applied, feedback)
        turn, _ = await tool_loop(ctx, state, "fix", system, context, FixerTurn, settings.agent_fix_max_tool_calls)
        if turn is None or turn.patch is None:
            if state.stop_reason is not None:
                return fix_stopped(result)
            feedback = "Your answer was not a usable patch. Answer with action final and a patch."
            result = result.model_copy(update={"attempts": attempt, "reason": FixReason.INVALID_OUTPUT})
            continue
        patch = turn.patch
        result = result.model_copy(update={"attempts": attempt, "rationale": patch.rationale})
        prepared = await asyncio.to_thread(
            prepare_patch, ctx.repo_dir, ctx.repo_map, applied, patch, record.repro_test or "", settings
        )
        if prepared.problems:
            feedback = "The patch was not applied: " + "; ".join(prepared.problems)
            result = result.model_copy(update={"reason": FixReason.PATCH_INVALID, "output": feedback})
            continue
        changed = {**applied, **prepared.files}
        if ctx.clock() >= ctx.deadline:
            state.stop_reason = StopReason.DEADLINE
            return fix_stopped(result)
        repro = await run_fix_exec(
            ctx, {**changed, REPRO_FILE: record.repro_test or "", **fixed_repros}, [REPRO_FILE, *fixed_repros]
        )
        if repro.tampered:
            return result.model_copy(update={"reason": FixReason.ENV_TAMPERED, "output": None}), {}
        if not repro_passes(repro):
            feedback = (
                "With your patch the repro tests still fail (test_bugproof_fixed_* are earlier fixed bugs and must "
                "keep passing):\n" + failure_text(repro, settings)
            )
            result = result.model_copy(update={"reason": FixReason.REPRO_STILL_FAILS, "output": feedback})
            continue
        if ctx.clock() >= ctx.deadline:
            state.stop_reason = StopReason.DEADLINE
            return fix_stopped(result)
        suite_run = await run_fix_exec(ctx, changed, None)
        if suite_run.tampered:
            return result.model_copy(update={"reason": FixReason.ENV_TAMPERED, "output": None}), {}
        suite = compare_suite(ctx.baseline, suite_run, settings.agent_fix_max_listed_tests)
        if not suite.ok:
            feedback = regression_text(suite, suite_run)
            reason = FixReason.REGRESSION if suite.reason is None else FixReason.SUITE_BROKEN
            result = result.model_copy(
                update={"reason": reason, "output": cap_text(feedback, settings.agent_output_max_chars), "suite": suite}
            )
            continue
        fixed = result.model_copy(
            update={
                "status": FixStatus.FIXED,
                "reason": None,
                "edits": patch.edits,
                "diff": prepared.diff,
                "suite": suite,
                "warnings": prepared.warnings,
                "output": None,
            }
        )
        return fixed, prepared.files
    return result, {}


def fix_order(record: HypothesisRecord) -> tuple[int, int]:
    """Order in which confirmed bugs are fixed (and stored fixes are replayed): best rank first, then ``seq``.

    Args:
        record: Hypothesis record.

    Returns:
        Sort key.
    """
    return record.rank or UNRANKED, record.seq or 0


async def fix_node(ctx: AgentContext, state: AgentState) -> AgentState:
    """Node ``fix``: fix confirmed bugs one after another, each patch on top of the earlier accepted ones, under
    its own soft deadline (``agent_fix_timeout_s``), so a slow verification does not leave no time to fix.

    Accepted fixes from an earlier attempt are replayed first, so a retried attempt continues on the same files.

    Args:
        ctx: Agent context (its deadline is replaced by the fix deadline).
        state: Graph state.

    Returns:
        The state with fix outcomes; ``fix_stop_reason`` says why fixing stopped early.

    Raises:
        AppError: LLM_UNAVAILABLE and other errors the job decides on.
    """
    verify_stop = state.stop_reason
    state.stop_reason = None
    ctx.deadline = ctx.clock() + ctx.settings.agent_fix_timeout_s
    ordered = sorted(
        (record for record in state.hypotheses if record.status in PROVEN and record.repro_test and record.seq),
        key=fix_order,
    )
    done = [record for record in ordered if record.fix is not None and record.fix.status == FixStatus.FIXED]
    applied = await asyncio.to_thread(
        rebuild_applied, ctx.repo_dir, ctx.repo_map, [record.fix for record in done if record.fix], ctx.settings
    )
    fixed_repros = {FIXED_REPRO_FILE.format(seq=record.seq): record.repro_test or "" for record in done}
    for record in ordered:
        if not needs_fix(record):
            continue
        reason = stop_reason(ctx, state)
        if reason is not None:
            state.stop_reason = reason
            break
        try:
            outcome = await fix_record(ctx, state, record, applied, fixed_repros)
        except AppError as exc:
            if exc.code != ErrorCode.SANDBOX_UNAVAILABLE or exc.details.get("reason") != "session_unusable":
                raise
            state.stop_reason = StopReason.SANDBOX_UNUSABLE
            break
        if outcome is None:
            break
        fix, files = outcome
        record.fix = fix
        if fix.status == FixStatus.FIXED:
            record.status = FindingStatus.FIXED
            applied.update(files)
            fixed_repros[FIXED_REPRO_FILE.format(seq=record.seq)] = record.repro_test or ""
        await ctx.store.save_fix(fix)
        logger.info(
            "agent_fix",
            extra={
                "seq": fix.seq,
                "status": fix.status.value,
                "reason": fix.reason,
                "attempts": fix.attempts,
                "warnings": len(fix.warnings),
            },
        )
        if state.stop_reason is not None:
            break
    state.fix_stop_reason = state.stop_reason
    state.stop_reason = verify_stop
    return state


async def report_node(ctx: AgentContext, state: AgentState) -> AgentState:
    """Node ``report``: store the final summary; the report itself is built from the stored findings on request.

    Args:
        ctx: Agent context.
        state: Graph state.

    Returns:
        The unchanged state.
    """
    await ctx.store.save_summary(summarize(ctx, state, AgentPhase.DONE))
    return state


NODES: dict[AgentNode, Callable[[AgentContext, AgentState], Awaitable[AgentState]]] = {
    AgentNode.HUNT: hunt_node,
    AgentNode.TRIAGE: triage_node,
    AgentNode.VERIFY: verify_node,
    AgentNode.FIX: fix_node,
    AgentNode.REPORT: report_node,
}


def node_event(state: AgentState, node: AgentNode) -> dict[str, Any]:
    """Small event payload after a node ran: counts only, never code or prompts.

    Args:
        state: Graph state.
        node: Node that ran.

    Returns:
        Payload fields.
    """
    stopped = state.fix_stop_reason if node == AgentNode.FIX else state.stop_reason
    payload: dict[str, Any] = {"stop_reason": stopped.value if stopped else None}
    if node == AgentNode.HUNT:
        payload |= {"hypotheses": len(state.hypotheses), "dropped": state.dropped}
    elif node == AgentNode.TRIAGE:
        payload["selected"] = sum(record.selected for record in state.hypotheses)
    elif node == AgentNode.VERIFY:
        statuses = [record.status for record in state.hypotheses if record.selected]
        payload |= {
            "confirmed": sum(status in PROVEN for status in statuses),
            "rejected": statuses.count(FindingStatus.REJECTED),
            "unverified": statuses.count(FindingStatus.UNVERIFIED),
        }
    elif node == AgentNode.FIX:
        fixes = [record.fix for record in state.hypotheses if record.fix is not None]
        payload |= {
            "fixed": sum(fix.status == FixStatus.FIXED for fix in fixes),
            "fix_failed": sum(fix.status == FixStatus.FAILED for fix in fixes),
            "flagged": sum(fix.status == FixStatus.FIXED and bool(fix.warnings) for fix in fixes),
        }
    return payload


async def run_graph(ctx: AgentContext, state: AgentState) -> AgentState:
    """Run nodes from ``state.node`` until END, following ``TRANSITIONS``, with a step event around each node.

    Args:
        ctx: Agent context.
        state: Starting state (``node`` says where to start, which is how a retried attempt resumes).

    Returns:
        The final state.

    Raises:
        AppError: INTERNAL_ERROR when the graph does not end within ``MAX_GRAPH_STEPS``; anything a node raises.
    """
    for _ in range(MAX_GRAPH_STEPS):
        if state.node == AgentNode.END:
            return state
        node = state.node
        state.visited.append(node)
        await ctx.store.emit(EventType.STEP_STARTED, {"step": node.value})
        state = await NODES[node](ctx, state)
        await ctx.store.emit(EventType.STEP_FINISHED, {"step": node.value, **node_event(state, node)})
        state.node = next_node(state)
    raise AppError(ErrorCode.INTERNAL_ERROR, "Agent graph did not finish", {"reason": "graph_loop"})


def resume_state(summary: AgentSummary | None, records: list[HypothesisRecord]) -> AgentState:
    """Rebuild the graph state from what earlier attempts stored.

    Args:
        summary: Stored agent summary, or None when no attempt got past the hunt.
        records: Stored agent hypotheses.

    Returns:
        A state that starts at HUNT (nothing stored), VERIFY (hypotheses stored) or END (already done).
    """
    if summary is None:
        return AgentState(node=AgentNode.HUNT)
    if summary.phase == AgentPhase.DONE:
        return AgentState(node=AgentNode.END, hypotheses=records, dropped=summary.dropped)
    return AgentState(node=AgentNode.VERIFY, hypotheses=records, dropped=summary.dropped)


async def run_agent_phase(ctx: AgentContext, state: AgentState) -> AgentState:
    """Run the agent graph under a hard time limit; the soft deadline in ``ctx`` normally ends it first.

    When the hard limit hits, the summary is still written by running the REPORT node alone.

    Args:
        ctx: Agent context.
        state: Starting state from ``resume_state``.

    Returns:
        The final state.

    Raises:
        AppError: LLM_UNAVAILABLE and other errors the job decides on.
    """
    state.fix_enabled = ctx.settings.agent_fix_enabled
    scope = asyncio.timeout(agent_hard_limit_s(ctx.settings))
    try:
        async with scope:
            return await run_graph(ctx, state)
    except TimeoutError:
        if not scope.expired():
            raise
    logger.warning("agent_hard_timeout")
    state.stop_reason = StopReason.DEADLINE
    state.node = AgentNode.REPORT
    return await run_graph(ctx, state)
