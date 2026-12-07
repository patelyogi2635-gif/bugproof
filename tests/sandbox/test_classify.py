import pytest

from app.sandbox.controller import classify
from app.sandbox.model import BaselineStatus, JunitReport, ReportState

OK = JunitReport(state=ReportState.OK, total=2, passed=2)
WITH_FAILURE = JunitReport(state=ReportState.OK, total=2, passed=1, failed=1)
WITH_ERROR = JunitReport(state=ReportState.OK, total=1, errors=1)
MISSING = JunitReport(state=ReportState.MISSING)
INVALID = JunitReport(state=ReportState.INVALID)
TOO_LARGE = JunitReport(state=ReportState.TOO_LARGE)


@pytest.mark.parametrize(
    ("exit_code", "timed_out", "oom", "report", "expected"),
    [
        (0, False, False, OK, BaselineStatus.PASSED),
        (1, False, False, WITH_FAILURE, BaselineStatus.FAILED),
        (1, False, False, OK, BaselineStatus.FAILED),
        (0, False, False, WITH_FAILURE, BaselineStatus.FAILED),
        (0, False, False, WITH_ERROR, BaselineStatus.FAILED),
        (5, False, False, MISSING, BaselineStatus.NO_TESTS),
        (2, False, False, WITH_ERROR, BaselineStatus.COLLECTION_ERROR),
        (3, False, False, OK, BaselineStatus.PYTEST_ERROR),
        (4, False, False, MISSING, BaselineStatus.PYTEST_ERROR),
        (None, True, False, MISSING, BaselineStatus.TIMEOUT),
        (0, True, False, OK, BaselineStatus.TIMEOUT),
        (137, False, True, MISSING, BaselineStatus.OOM),
        (137, False, False, MISSING, BaselineStatus.REPORT_MISSING),
        (137, False, False, OK, BaselineStatus.PYTEST_ERROR),
        (0, False, False, MISSING, BaselineStatus.REPORT_MISSING),
        (0, False, False, INVALID, BaselineStatus.REPORT_INVALID),
        (0, False, False, TOO_LARGE, BaselineStatus.REPORT_TOO_LARGE),
        (-15, False, False, OK, BaselineStatus.PYTEST_ERROR),
    ],
)
def test_classification_table(
    exit_code: int | None, timed_out: bool, oom: bool, report: JunitReport, expected: BaselineStatus
) -> None:
    assert classify(exit_code, timed_out, oom, report) == expected


def test_conftest_that_exits_zero_before_tests_is_not_a_pass() -> None:
    assert classify(0, False, False, MISSING) == BaselineStatus.REPORT_MISSING


def test_forged_passing_report_cannot_hide_a_failing_exit_code() -> None:
    assert classify(1, False, False, OK) == BaselineStatus.FAILED
