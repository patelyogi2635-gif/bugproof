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
    REPORT = "report"
    END = "end"


class Condition(StrEnum):
    STOPPED = "stopped"
    NO_HYPOTHESES = "no_hypotheses"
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


def check_action_fields[T: HunterTurn | VerifierTurn](turn: T, final_field: str | None) -> T:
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


class TriageItem(BaseModel):
    index: int = Field(ge=0, description="Index of the hypothesis in the list.")
    score: int = Field(ge=0, le=10, description="0-10: how likely it is a real bug that one small test can show.")


class TriageResult(BaseModel):
    ranking: list[TriageItem] = Field(max_length=50)


class HypothesisRecord(BaseModel):
    hypothesis: BugHypothesis
    fingerprint: str
    seq: int | None = None
    rank: int | None = None
    selected: bool = False
    status: FindingStatus = FindingStatus.UNVERIFIED
    reason: RejectReason | None = None


class CitedEvidence(BaseModel):
    kind: EvidenceKind
    file: str | None = None
    line: int | None = None
    rule: str | None = None
    explanation: str
    cited_text: str | None = Field(default=None, description="The repository's own text at file:line.")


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
    llm_calls: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)


class AgentState(BaseModel):
    node: AgentNode = AgentNode.HUNT
    hypotheses: list[HypothesisRecord] = Field(default_factory=list)
    dropped: int = Field(default=0, ge=0)
    stop_reason: StopReason | None = None
    llm_calls: int = Field(default=0, ge=0)
    visited: list[AgentNode] = Field(default_factory=list)


ReproRunner = Callable[[dict[str, str], list[str], float], Awaitable[SessionExec | None]]
HypothesesSaver = Callable[[list[HypothesisRecord], AgentSummary], Awaitable[dict[str, int]]]
VerdictSaver = Callable[[Verdict], Awaitable[None]]
SummarySaver = Callable[[AgentSummary], Awaitable[None]]
EventEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]


class AgentStore(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    save_hypotheses: HypothesesSaver
    save_verdict: VerdictSaver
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
    store: AgentStore
    deadline: float
    clock: Callable[[], float]
