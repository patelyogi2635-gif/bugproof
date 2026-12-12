import pytest

from app.agent.controller import extract_actual, failure_kind, judge_repro, same_proof, same_value
from app.agent.model import BugHypothesis, FailureKind, RejectReason, ReproCheck
from app.sandbox.model import JunitReport, ReportState, SessionExec
from tests.agent.fakes import (
    CHUNK_FAILURE,
    CHUNK_HYPOTHESIS,
    IMPORT_FAILURE,
    TOTAL_FAILURE,
    WRONG_EXPECTATION_HYPOTHESIS,
    errored_exec,
    failed_exec,
    hypothesis_with,
    passed_exec,
)

CHUNK = BugHypothesis.model_validate(CHUNK_HYPOTHESIS)
WRONG = BugHypothesis.model_validate(WRONG_EXPECTATION_HYPOTHESIS)
RAISES_KEY_ERROR = BugHypothesis.model_validate(
    hypothesis_with(predicted_actual={"kind": "raises", "value": "KeyError"})
)


@pytest.mark.parametrize(
    ("message", "kind", "name"),
    [
        ("assert 3 == 4", FailureKind.ASSERTION, "AssertionError"),
        ("AssertionError: BUGPROOF_ACTUAL=3", FailureKind.ASSERTION, "AssertionError"),
        ("KeyError: 'x'", FailureKind.EXCEPTION, "KeyError"),
        ("json.decoder.JSONDecodeError: Expecting value", FailureKind.EXCEPTION, "JSONDecodeError"),
        ("ZeroDivisionError", FailureKind.EXCEPTION, "ZeroDivisionError"),
        ("ModuleNotFoundError: No module named 'x'", FailureKind.BROKEN_TEST, "ModuleNotFoundError"),
        ("NameError: name 'x' is not defined", FailureKind.BROKEN_TEST, "NameError"),
        ("Failed: DID NOT RAISE <class 'ValueError'>", FailureKind.DID_NOT_RAISE, None),
        ("Failed: Timeout >60.0s", FailureKind.TIMEOUT, None),
        ("Failed: forced", FailureKind.PYTEST_FAILED, None),
        ("", FailureKind.UNKNOWN, None),
        (None, FailureKind.UNKNOWN, None),
        ("<weird> output", FailureKind.UNKNOWN, None),
    ],
)
def test_failure_kind(message: str | None, kind: FailureKind, name: str | None) -> None:
    assert failure_kind(message) == (kind, name)


def test_actual_comes_from_the_message_or_e_lines_never_the_source_line() -> None:
    details = '>       assert actual == 7, f"BUGPROOF_ACTUAL={actual!r}"\nE       AssertionError: BUGPROOF_ACTUAL=6'

    assert extract_actual("AssertionError: BUGPROOF_ACTUAL=[1, 2]\nassert", None) == "[1, 2]"
    assert extract_actual("assert 6 == 7", details) == "6"
    assert extract_actual("assert 6 == 7", '>  f"BUGPROOF_ACTUAL={actual!r}"') is None


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("[[1, 2], [3, 4]]", "[[1,2],[3,4]]", True),
        ("'abc'", '"abc"', True),
        ("5", "6", False),
        ("<object at 0x1>", "<object  at 0x1>", True),
        ("{'a': 1}", "{'a': 2}", False),
    ],
)
def test_same_value(left: str, right: str, same: bool) -> None:
    assert same_value(left, right) is same


def test_seeded_bug_is_confirmed_when_the_failure_shows_the_predicted_value() -> None:
    check = judge_repro(CHUNK_FAILURE, CHUNK)

    assert check.confirmed and check.reason is None
    assert (check.kind, check.actual) == (FailureKind.ASSERTION, "[[1, 2], [3, 4]]")


def test_wrong_expectation_is_rejected_as_unexpected_failure() -> None:
    check = judge_repro(TOTAL_FAILURE, WRONG)

    assert not check.confirmed
    assert (check.reason, check.actual) == (RejectReason.UNEXPECTED_FAILURE, "6")


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (IMPORT_FAILURE, RejectReason.COLLECTION_ERROR),
        (failed_exec("ModuleNotFoundError: No module named 'x'"), RejectReason.COLLECTION_ERROR),
        (passed_exec(), RejectReason.PASSES),
        (failed_exec("assert [[1, 2], [3, 4]] == [[1, 2], [3, 4], [5]]"), RejectReason.UNEXPECTED_FAILURE),
        (failed_exec("TypeError: bad operand"), RejectReason.UNEXPECTED_FAILURE),
        (failed_exec("Failed: Timeout >60.0s"), RejectReason.TIMEOUT),
        (SessionExec(timed_out=True, junit=JunitReport(state=ReportState.MISSING)), RejectReason.TIMEOUT),
        (SessionExec(exit_code=1, junit=JunitReport(state=ReportState.INVALID)), RejectReason.COLLECTION_ERROR),
        (errored_exec("failed on setup with fixture 'db' not found"), RejectReason.COLLECTION_ERROR),
    ],
)
def test_runs_that_do_not_prove_the_bug_are_rejected(result: SessionExec, reason: RejectReason) -> None:
    check = judge_repro(result, CHUNK)

    assert not check.confirmed and check.reason == reason


def test_predicted_exception_must_match() -> None:
    assert judge_repro(failed_exec("KeyError: 'missing'"), RAISES_KEY_ERROR).confirmed
    wrong = judge_repro(failed_exec("ValueError: nope"), RAISES_KEY_ERROR)
    assert (wrong.confirmed, wrong.reason) == (False, RejectReason.UNEXPECTED_FAILURE)


def test_did_not_raise_confirms_a_returns_prediction() -> None:
    check = judge_repro(failed_exec("Failed: DID NOT RAISE <class 'ValueError'>"), CHUNK)

    assert check.confirmed and check.kind == FailureKind.DID_NOT_RAISE


def test_every_failing_test_must_show_the_predicted_value() -> None:
    result = failed_exec("AssertionError: BUGPROOF_ACTUAL=[[1, 2], [3, 4]]")
    other = failed_exec("AssertionError: BUGPROOF_ACTUAL=[]").junit.tests[0]
    junit = result.junit.model_copy(update={"tests": [*result.junit.tests, other], "total": 2, "failed": 2})

    check = judge_repro(result.model_copy(update={"junit": junit}), CHUNK)

    assert check.reason == RejectReason.UNEXPECTED_FAILURE


def test_flake_guard_needs_the_same_actual_twice() -> None:
    first = ReproCheck(kind=FailureKind.ASSERTION, actual="[1]", confirmed=True)

    assert same_proof(first, ReproCheck(kind=FailureKind.ASSERTION, actual="[1]", confirmed=True))
    assert not same_proof(first, ReproCheck(kind=FailureKind.ASSERTION, actual="[2]", confirmed=True))
    assert not same_proof(first, ReproCheck(kind=FailureKind.UNKNOWN, reason=RejectReason.PASSES))
