from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config import Settings
from app.llm.model import LLMRuntime, RunBudget
from app.repomap.model import RepoMap
from app.runs.model import FindingStatus
from app.sandbox.model import SandboxReport, SessionExec
from app.scanners.model import ScanFinding, Severity

SHORT_TEXT = 300
LONG_TEXT = 500


class AgentNode(StrEnum):
    HUNT = "hunt"
    TRIAGE = "triage"
    VERIFY = "verify"
    FIX = "fix"
    REPORT = "report"
    END = "end"


class Condition(StrEnum):
    STOPPED = "stopped"
    NO_HYPOTHESES = "no_hypotheses"
    NOTHING_TO_FIX = "nothing_to_fix"
    OUT_OF_BUDGET = "out_of_budget"
    ALWAYS = "always"


class StopReason(StrEnum):
    TOKEN_BUDGET = "token_budget"
    LLM_CALL_LIMIT = "llm_call_limit"
    DEADLINE = "deadline"
    SANDBOX_UNUSABLE = "sandbox_unusable"


class AgentPhase(StrEnum):
    VERIFY = "verify"
    DONE = "done"


class EvidenceKind(StrEnum):
    DOCSTRING = "docstring"
    TYPE_HINT = "type_hint"
    TEST = "test"
    COMMENT = "comment"
    README = "readme"
    LANGUAGE_RULE = "language_rule"


class ActualKind(StrEnum):
    RETURNS = "returns"
    RAISES = "raises"


class FailureKind(StrEnum):
    ASSERTION = "assertion"
    EXCEPTION = "exception"
    DID_NOT_RAISE = "did_not_raise"
    BROKEN_TEST = "broken_test"
    TIMEOUT = "timeout"
    PYTEST_FAILED = "pytest_failed"
    UNKNOWN = "unknown"


class RejectReason(StrEnum):
    EVIDENCE_INVALID = "evidence_invalid"
    STATIC_CHECK = "static_check"
    PASSES = "passes"
    COLLECTION_ERROR = "collection_error"
    UNEXPECTED_FAILURE = "unexpected_failure"
    FLAKY = "flaky"
    TIMEOUT = "timeout"
    ENV_TAMPERED = "env_tampered"
    INVALID_OUTPUT = "invalid_output"


class FixStatus(StrEnum):
    FIXED = "fixed"
    FAILED = "failed"


class FixReason(StrEnum):
    INVALID_OUTPUT = "invalid_output"
    PATCH_INVALID = "patch_invalid"
    REPRO_STILL_FAILS = "repro_still_fails"
    REGRESSION = "regression"
    SUITE_BROKEN = "suite_broken"
    ENV_TAMPERED = "env_tampered"
    STOPPED = "stopped"


class ToolAction(StrEnum):
    READ_FILE = "read_file"
    SEARCH_CODE = "search_code"
    GET_REPO_MAP = "get_repo_map"
    GET_FINDINGS = "get_findings"
    GET_BASELINE = "get_baseline"
    FINAL = "final"


class Evidence(BaseModel):
    kind: EvidenceKind = Field(description="Where the expected behavior is stated.")
    file: str | None = Field(
        default=None, max_length=SHORT_TEXT, description="Repository path of the cited text; null for language_rule."
    )
    line: int | None = Field(
        default=None, ge=1, description="Line number of the cited text, as read_file shows it; null for language_rule."
    )
    rule: str | None = Field(
        default=None, max_length=SHORT_TEXT, description="Name of the Python language rule, for language_rule only."
    )
    explanation: str = Field(
        min_length=1, max_length=SHORT_TEXT, description="Why this proves the expected behavior is the correct one."
    )

    @model_validator(mode="after")
    def check_reference(self) -> "Evidence":
        """Require a file and line for cited text, and a rule name for a language rule.

        Returns:
            The unchanged evidence.

        Raises:
            ValueError: When the reference does not match the kind.
        """
        if self.kind == EvidenceKind.LANGUAGE_RULE:
            if not self.rule:
                raise ValueError("language_rule evidence needs a rule name")
        elif not self.file or self.line is None:
            raise ValueError(f"{self.kind.value} evidence needs file and line")
        return self


class PredictedActual(BaseModel):
    kind: ActualKind = Field(description="Whether the buggy code returns a wrong value or raises.")
    value: str = Field(
        min_length=1,
        max_length=SHORT_TEXT,
        description="For returns: the Python repr of the wrong value it returns. For raises: the exception class name.",
    )


class BugHypothesis(BaseModel):
    file: str = Field(min_length=1, max_length=SHORT_TEXT, description="Repository path of the buggy code.")
    line: int = Field(ge=1, description="Line of the buggy code.")
    function: str = Field(min_length=1, max_length=200, description="Function or method name, e.g. Signer.sign.")
    claim: str = Field(min_length=1, max_length=SHORT_TEXT, description="One sentence: what is wrong.")
    expected: str = Field(min_length=1, max_length=SHORT_TEXT, description="The correct behavior for a concrete input.")
    predicted_actual: PredictedActual
    evidence: list[Evidence] = Field(min_length=1, max_length=3)
    test_idea: str = Field(min_length=1, max_length=SHORT_TEXT, description="Concrete input and check for a test.")
    severity: Severity
    related_scan_seq: int | None = Field(default=None, ge=1, description="seq of a scan lead this confirms, if any.")


class HunterTurn(BaseModel):
    action: ToolAction
    path: str | None = Field(default=None, max_length=SHORT_TEXT)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    query: str | None = Field(default=None, max_length=100)
    hypotheses: list[BugHypothesis] | None = Field(default=None, description="Only with action final.")

    @model_validator(mode="after")
    def check_action(self) -> "HunterTurn":
        """Require the fields each action needs.

        Returns:
            The unchanged turn.

        Raises:
            ValueError: When a field the action needs is missing.
        """
        return check_action_fields(self, "hypotheses" if self.hypotheses is not None else None)


class ReproTest(BaseModel):
    code: str = Field(min_length=1, description="Complete pytest file.")
    rationale: str = Field(min_length=1, max_length=SHORT_TEXT, description="How the test shows the bug.")


class VerifierTurn(BaseModel):
    action: ToolAction
    path: str | None = Field(default=None, max_length=SHORT_TEXT)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    query: str | None = Field(default=None, max_length=100)
    repro: ReproTest | None = Field(default=None, description="Only with action final.")

    @model_validator(mode="after")
    def check_action(self) -> "VerifierTurn":
        """Require the fields each action needs.

        Returns:
            The unchanged turn.

        Raises:
            ValueError: When a field the action needs is missing.
        """
        return check_action_fields(self, "repro" if self.repro is not None else None)


class CodeEdit(BaseModel):
    file: str = Field(min_length=1, max_length=SHORT_TEXT, description="Repository path of the file to change.")
    search: str = Field(
        min_length=1, description="Exact, contiguous text of the current file that occurs once; no line numbers."
    )
    replace: str = Field(description="Text that takes its place.")


class FixPatch(BaseModel):
    edits: list[CodeEdit] = Field(min_length=1, max_length=20)
    rationale: str = Field(min_length=1, max_length=SHORT_TEXT, description="One sentence: why this fixes the bug.")


class FixerTurn(BaseModel):
    action: ToolAction
    path: str | None = Field(default=None, max_length=SHORT_TEXT)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    query: str | None = Field(default=None, max_length=100)
    patch: FixPatch | None = Field(default=None, description="Only with action final.")

    @model_validator(mode="after")
    def check_action(self) -> "FixerTurn":
        """Require the fields each action needs.

        Returns:
            The unchanged turn.

        Raises:
            ValueError: When a field the action needs is missing.
        """
        return check_action_fields(self, "patch" if self.patch is not None else None)


def check_action_fields[T: HunterTurn | VerifierTurn | FixerTurn](turn: T, final_field: str | None) -> T:
    """Shared rule for agent turns: ``final`` carries the answer, ``read_file`` a path, ``search_code`` a query.

    Args:
        turn: Parsed turn.
        final_field: Name of the answer field when it is set, else None.

    Returns:
        The unchanged turn.

    Raises:
        ValueError: When a field the action needs is missing.
    """
    if turn.action == ToolAction.FINAL and final_field is None:
        raise ValueError("action final needs the answer field")
    if turn.action == ToolAction.READ_FILE and not turn.path:
        raise ValueError("read_file needs path")
    if turn.action == ToolAction.SEARCH_CODE and not turn.query:
        raise ValueError("search_code needs query")
    return turn


class ReadFileArgs(BaseModel):
    path: str = Field(min_length=1, max_length=SHORT_TEXT, description="Repository-relative path, e.g. pkg/mod.py.")
    start_line: int | None = Field(default=None, ge=1, description="First line to show; 1 when omitted.")
    end_line: int | None = Field(default=None, ge=1, description="Last line to show.")


class SearchCodeArgs(BaseModel):
    query: str = Field(min_length=1, max_length=100, description="Literal text to find, not a regex.")


class NoArgs(BaseModel):
    pass


class HunterAnswer(BaseModel):
    hypotheses: list[BugHypothesis] = Field(description="Suspected bugs, best first; empty when nothing solid.")


class VerifierAnswer(BaseModel):
    repro: ReproTest


class FixerAnswer(BaseModel):
    patch: FixPatch


class ToolRequest(BaseModel):
    action: ToolAction
    path: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    query: str | None = None


class ToolStats(BaseModel):
    calls: int = Field(default=0, ge=0)
    files_read: list[str] = Field(default_factory=list)
    source_in_prompt: bool = False


class TriageItem(BaseModel):
    index: int = Field(ge=0, description="Index of the hypothesis in the list.")
    score: int = Field(ge=0, le=10, description="0-10: how likely it is a real bug that one small test can show.")


class TriageResult(BaseModel):
    ranking: list[TriageItem] = Field(max_length=50)


class SuiteCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: bool
    reason: str | None = Field(default=None, description="Why the suite could not be compared, when it could not.")
    total: int = Field(default=0, ge=0)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    baseline_passed: int = Field(default=0, ge=0)
    new_failures: list[str] = Field(default_factory=list, description="Tests failing now that did not fail before.")
    lost_passes: list[str] = Field(
        default_factory=list, description="Tests that passed in the baseline and now fail, skip or are missing."
    )


class PreparedPatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    files: dict[str, str] = Field(default_factory=dict, description="Changed files, full new text.")
    edits: list[CodeEdit] = Field(default_factory=list, description="The patch's edits with normalized paths.")
    diff: str = ""
    changed_lines: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


class FixResult(BaseModel):
    seq: int
    status: FixStatus
    reason: FixReason | None = None
    attempts: int = Field(default=0, ge=0)
    edits: list[CodeEdit] = Field(default_factory=list, description="The accepted edits, in the order applied.")
    diff: str | None = None
    rationale: str | None = None
    suite: SuiteCheck | None = None
    warnings: list[str] = Field(default_factory=list)
    output: str | None = Field(default=None, description="What went wrong with the last attempt (capped).")


class HypothesisRecord(BaseModel):
    hypothesis: BugHypothesis
    fingerprint: str
    seq: int | None = None
    rank: int | None = None
    selected: bool = False
    status: FindingStatus = FindingStatus.UNVERIFIED
    reason: RejectReason | None = None
    repro_test: str | None = None
    verify_output: str | None = None
    fix: FixResult | None = None


class CitedEvidence(BaseModel):
    kind: EvidenceKind
    file: str | None = None
    line: int | None = None
    rule: str | None = None
    explanation: str
    cited_text: str | None = Field(default=None, description="The repository's own text at file:line.")


class PythonLines(BaseModel):
    docstrings: set[int]
    comments: set[int]
    annotations: set[int]


class EvidenceCheck(BaseModel):
    kept: list[CitedEvidence] = Field(default_factory=list)
    dropped: int = Field(default=0, ge=0, description="Citations of a real line that is not what their kind says.")


class ReproCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: FailureKind
    exception: str | None = None
    actual: str | None = None
    confirmed: bool = False
    reason: RejectReason | None = None


class Verdict(BaseModel):
    seq: int
    status: FindingStatus
    reason: RejectReason | None = None
    attempts: int = Field(default=0, ge=0)
    repro_test: str | None = None
    verify_output: str | None = None
    failure: ReproCheck | None = None
    evidence: list[CitedEvidence] = Field(default_factory=list)


class AgentSummary(BaseModel):
    phase: AgentPhase
    stop_reason: StopReason | None = None
    skipped_reason: str | None = None
    hypotheses: int = Field(default=0, ge=0)
    dropped: int = Field(default=0, ge=0)
    selected: int = Field(default=0, ge=0)
    confirmed: int = Field(default=0, ge=0)
    rejected: int = Field(default=0, ge=0)
    unverified: int = Field(default=0, ge=0)
    fixed: int = Field(default=0, ge=0)
    fix_failed: int = Field(default=0, ge=0)
    fix_flagged: int = Field(default=0, ge=0)
    fix_stop_reason: StopReason | None = None
    llm_calls: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)


class AgentState(BaseModel):
    node: AgentNode = AgentNode.HUNT
    hypotheses: list[HypothesisRecord] = Field(default_factory=list)
    dropped: int = Field(default=0, ge=0)
    stop_reason: StopReason | None = None
    fix_stop_reason: StopReason | None = None
    fix_enabled: bool = True
    llm_calls: int = Field(default=0, ge=0)
    visited: list[AgentNode] = Field(default_factory=list)


ReproRunner = Callable[[dict[str, str], list[str], float], Awaitable[SessionExec | None]]
SuiteRunner = Callable[[dict[str, str]], Awaitable[SessionExec | None]]
HypothesesSaver = Callable[[list[HypothesisRecord], AgentSummary], Awaitable[dict[str, int]]]
VerdictSaver = Callable[[Verdict], Awaitable[None]]
SummarySaver = Callable[[AgentSummary], Awaitable[None]]
FixSaver = Callable[[FixResult], Awaitable[None]]
EventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]


class AgentStore(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    save_hypotheses: HypothesesSaver
    save_verdict: VerdictSaver
    save_fix: FixSaver
    save_summary: SummarySaver
    emit: EventEmitter


class AgentContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    settings: Settings
    runtime: LLMRuntime
    budget: RunBudget
    repo_dir: Path
    repo_map: RepoMap
    scan_findings: list[ScanFinding] = Field(default_factory=list)
    baseline: SandboxReport
    run_repro: ReproRunner
    run_suite: SuiteRunner
    store: AgentStore
    deadline: float
    clock: Callable[[], float]
