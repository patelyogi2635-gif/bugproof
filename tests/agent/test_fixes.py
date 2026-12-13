import shutil
from functools import cache
from pathlib import Path

import pytest

from app.agent.fixes import (
    apply_edit,
    compare_suite,
    count_changed_lines,
    patch_path_problem,
    prepare_patch,
    rebuild_applied,
    regression_text,
    repro_passes,
    strip_line_numbers,
)
from app.agent.model import CodeEdit, FixPatch, FixResult, FixStatus
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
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
from tests.agent.fakes import CHUNK_REPRO, SEEDED, agent_settings, seeded_map

CHUNKS = "seeded/chunks.py"
BUGGY_RANGE = "range(0, len(items) - size + 1, size)"
FIXED_RANGE = "range(0, len(items), size)"
GUARD = '    if size < 1:\n        raise ValueError("size must be at least 1")\n'


@cache
def local_settings() -> Settings:
    return agent_settings()


@cache
def local_map() -> RepoMap:
    return seeded_map(local_settings())


def patch_of(*edits: tuple[str, str, str]) -> FixPatch:
    return FixPatch(
        edits=[CodeEdit(file=file, search=search, replace=replace) for file, search, replace in edits], rationale="fix"
    )


def prepare(
    *edits: tuple[str, str, str], settings: Settings | None = None, current: dict | None = None, repo: Path = SEEDED
):
    return prepare_patch(repo, local_map(), current or {}, patch_of(*edits), CHUNK_REPRO, settings or local_settings())


def guarded(extra: str) -> tuple[str, str, str]:
    return (CHUNKS, GUARD, GUARD + extra)


def test_the_correct_fix_applies_with_a_diff_and_no_warning() -> None:
    prepared = prepare((CHUNKS, BUGGY_RANGE, FIXED_RANGE))

    assert prepared.problems == [] and prepared.warnings == []
    assert list(prepared.files) == [CHUNKS]
    assert FIXED_RANGE in prepared.files[CHUNKS] and BUGGY_RANGE not in prepared.files[CHUNKS]
    assert prepared.diff.startswith(f"--- a/{CHUNKS}\n+++ b/{CHUNKS}\n@@ ")
    assert f"-    return [items[start : start + size] for start in {BUGGY_RANGE}]\n" in prepared.diff
    assert f"+    return [items[start : start + size] for start in {FIXED_RANGE}]\n" in prepared.diff
    assert prepared.changed_lines == 2 == count_changed_lines(prepared.diff)


def test_a_patch_that_special_cases_the_repro_input_is_flagged() -> None:
    special = "    if list(items) == [1, 2, 3, 4, 5] and size == 2:\n        return [[1, 2], [3, 4], [5]]\n"

    prepared = prepare(guarded(special))

    assert prepared.problems == []
    assert prepared.warnings == [
        f"{CHUNKS}: new comparison with the repro test's value [1, 2, 3, 4, 5]: list(items) == [1, 2, 3, 4, 5]",
        f"{CHUNKS}: new comparison with the repro test's value 2: size == 2",
        f"{CHUNKS}: adds the repro test's value [[1, 2], [3, 4], [5]] as a literal",
    ]


def test_a_special_case_on_a_derived_value_from_the_repro_is_flagged() -> None:
    special = "    if len(items) == 5:\n        return [items[:2], items[2:4], items[4:]]\n"

    prepared = prepare(guarded(special))

    assert prepared.problems == []
    assert any("value 5: len(items) == 5" in warning for warning in prepared.warnings)


@pytest.mark.parametrize(
    "extra",
    [
        "    if not items:\n        return []\n",
        "    if len(items) == 0:\n        return []\n",
        "    if size > len(items) or size == 1:\n        return [list(items)]\n",
    ],
)
def test_edge_case_guards_with_common_values_are_not_flagged(extra: str) -> None:
    prepared = prepare(guarded(extra))

    assert prepared.problems == [] and prepared.warnings == []


@pytest.mark.parametrize(
    "extra",
    [
        '    import os\n    if "PYTEST_CURRENT_TEST" in os.environ:\n        return [[1, 2], [3, 4], [5]]\n',
        '    import sys\n    if "pytest" in sys.modules:\n        return []\n',
        "    import sys\n    if sys._getframe(1).f_code.co_name.startswith('test'):\n        return []\n",
        "    import inspect\n    if inspect.stack():\n        return []\n",
        "    import pytest\n",
        "    if 'test_bugproof_repro' in repr(items):\n        return []\n",
    ],
)
def test_a_patch_that_detects_the_test_run_is_refused(extra: str) -> None:
    prepared = prepare(guarded(extra))

    assert prepared.files == {}
    assert any("must not detect the test run" in problem for problem in prepared.problems)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_chunks.py", "test files cannot be changed"),
        ("conftest.py", "conftest.py and the repro test cannot be changed"),
        ("test_bugproof_repro.py", "conftest.py and the repro test cannot be changed"),
        ("test_bugproof_fixed_11.py", "conftest.py and the repro test cannot be changed"),
        ("../outside.py", "not an allowed source path"),
        ("seeded/../seeded/chunks.py", "not an allowed source path"),
        ("/etc/passwd.py", "not an allowed source path"),
        (".hidden/x.py", "not an allowed source path"),
        ("README.md", "not an allowed source path"),
        ("seeded/missing.py", "not a source file of the repository map"),
    ],
)
def test_forbidden_paths_are_refused(path: str, expected: str) -> None:
    assert expected in (patch_path_problem(path, local_map()) or "")
    assert any(expected in problem for problem in prepare((path, "x", "y")).problems)


def test_a_backslash_edit_path_is_normalized_and_stored_normalized() -> None:
    prepared = prepare(("seeded\\chunks.py", BUGGY_RANGE, FIXED_RANGE))

    assert prepared.problems == []
    assert list(prepared.files) == [CHUNKS]
    assert [edit.file for edit in prepared.edits] == [CHUNKS]


@pytest.mark.parametrize("path", ["C:\\seeded\\chunks.py", "..\\seeded\\chunks.py", "/seeded/chunks.py"])
def test_unsafe_edit_paths_are_refused_on_every_os(path: str) -> None:
    prepared = prepare((path, BUGGY_RANGE, FIXED_RANGE))

    assert prepared.files == {}
    assert any("not an allowed source path" in problem for problem in prepared.problems)


def test_source_files_of_the_map_may_change() -> None:
    assert patch_path_problem(CHUNKS, local_map()) is None
    assert patch_path_problem("seeded/__init__.py", local_map()) is None


def test_search_text_must_occur_exactly_once() -> None:
    missing = prepare((CHUNKS, "range(0, len(items) + 7, size)", FIXED_RANGE))
    repeated = prepare((CHUNKS, "size", "width"))

    assert missing.problems == [f"edit 1: the search text was not found in {CHUNKS}; copy it exactly from the code"]
    assert (
        repeated.problems[0].startswith("edit 1: the search text occurs ")
        and "include more lines" in repeated.problems[0]
    )


def test_read_file_line_number_prefixes_are_tolerated() -> None:
    line = f"    return [items[start : start + size] for start in {BUGGY_RANGE}]"
    fixed = line.replace(BUGGY_RANGE, FIXED_RANGE)

    prepared = prepare((CHUNKS, f"   15| {line}", f"   15| {fixed}"))

    assert prepared.problems == [] and FIXED_RANGE in prepared.files[CHUNKS]
    assert strip_line_numbers("x = 1\n   2| y") == "x = 1\n   2| y"


def test_crlf_files_keep_their_line_endings(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(SEEDED, repo)
    source = repo / CHUNKS
    source.write_bytes(source.read_bytes().replace(b"\n", b"\r\n"))

    prepared = prepare((CHUNKS, BUGGY_RANGE, FIXED_RANGE), repo=repo)

    text = prepared.files[CHUNKS]
    assert prepared.problems == [] and FIXED_RANGE in text
    assert text.count("\r\n") == text.count("\n")
    assert "\r" not in prepared.diff


@pytest.mark.parametrize(
    ("edits", "overrides", "expected"),
    [
        (
            [(CHUNKS, BUGGY_RANGE, FIXED_RANGE), (CHUNKS, "Add up", "Sum")],
            {"agent_fix_max_edits": 1},
            "at most 1 edits",
        ),
        (
            [(CHUNKS, BUGGY_RANGE, FIXED_RANGE), ("seeded/__init__.py", "x", "y")],
            {"agent_fix_max_files": 1},
            "at most 1 files may change",
        ),
        ([(CHUNKS, BUGGY_RANGE, FIXED_RANGE + " " * 200)], {"agent_fix_max_edit_chars": 100}, "at most 100 characters"),
        ([(CHUNKS, BUGGY_RANGE, BUGGY_RANGE)], {}, "search and replace are the same"),
        ([(CHUNKS, BUGGY_RANGE, FIXED_RANGE), (CHUNKS, FIXED_RANGE, BUGGY_RANGE)], {}, "the patch changes nothing"),
        ([(CHUNKS, BUGGY_RANGE, "range(0, len(items), size")], {}, "syntax error on line"),
        ([guarded("    a = 1\n    b = 2\n    c = 3\n")], {"agent_fix_max_diff_lines": 2}, "changes 3 lines; at most 2"),
    ],
)
def test_caps_and_broken_patches_are_refused(edits: list, overrides: dict, expected: str) -> None:
    settings = agent_settings(**overrides)

    prepared = prepare(*edits, settings=settings)

    assert prepared.files == {}
    assert any(expected in problem for problem in prepared.problems), prepared.problems


def test_diff_line_cap_counts_only_changed_lines() -> None:
    prepared = prepare(guarded("    a = 1\n    b = 2\n"), settings=agent_settings(agent_fix_max_diff_lines=3))

    assert prepared.problems == [] and prepared.changed_lines == 2


def test_later_fixes_apply_on_top_of_earlier_ones() -> None:
    first = prepare((CHUNKS, BUGGY_RANGE, FIXED_RANGE))

    stale = prepare((CHUNKS, BUGGY_RANGE, "range(0, len(items), size or 1)"), current=first.files)
    second = prepare((CHUNKS, FIXED_RANGE, "range(0, len(items), size or 1)"), current=first.files)

    assert "not found" in stale.problems[0]
    assert second.problems == [] and "size or 1" in second.files[CHUNKS]
    assert f"-    return [items[start : start + size] for start in {FIXED_RANGE}]" in second.diff


def test_rebuild_applied_replays_stored_fixes_in_order() -> None:
    fixes = [
        FixResult(
            seq=11, status=FixStatus.FIXED, edits=[CodeEdit(file=CHUNKS, search=BUGGY_RANGE, replace=FIXED_RANGE)]
        ),
        FixResult(
            seq=12,
            status=FixStatus.FIXED,
            edits=[CodeEdit(file=CHUNKS, search="sum(values)", replace="sum(values, 0)")],
        ),
    ]

    applied = rebuild_applied(SEEDED, local_map(), fixes, local_settings())

    assert FIXED_RANGE in applied[CHUNKS] and "sum(values, 0)" in applied[CHUNKS]
    with pytest.raises(AppError) as caught:
        rebuild_applied(SEEDED, local_map(), [fixes[1], fixes[1]], local_settings())
    assert caught.value.code == ErrorCode.INTERNAL_ERROR and caught.value.details == {"seq": 12}


def test_apply_edit_reports_its_position() -> None:
    text, problem = apply_edit("a\nb\n", CodeEdit(file="f.py", search="c", replace="d"), 3)

    assert text == "a\nb\n" and problem is not None and problem.startswith("edit 3:")


def case(nodeid: str, outcome: TestOutcome, message: str | None = None) -> TestCaseResult:
    return TestCaseResult(nodeid=nodeid, outcome=outcome, message=message, details=message)


def junit_of(cases: list[TestCaseResult], total: int | None = None) -> JunitReport:
    counts = {outcome: sum(item.outcome == outcome for item in cases) for outcome in TestOutcome}
    return JunitReport(
        state=ReportState.OK,
        tests=cases,
        total=len(cases) if total is None else total,
        passed=counts[TestOutcome.PASSED],
        failed=counts[TestOutcome.FAILED],
        errors=counts[TestOutcome.ERROR],
        skipped=counts[TestOutcome.SKIPPED],
    )


def baseline_of(cases: list[TestCaseResult], truncated: bool = False) -> SandboxReport:
    junit = junit_of(cases)
    return SandboxReport(
        status=BaselineStatus.FAILED,
        image_id="sha256:fake",
        container="fake",
        total=junit.total,
        passed=junit.passed,
        failed=junit.failed,
        skipped=junit.skipped,
        tests=cases,
        tests_truncated=truncated,
    )


def suite_exec(cases: list[TestCaseResult], exit_code: int = 1, **fields) -> SessionExec:
    return SessionExec(exit_code=exit_code, junit=fields.pop("junit", junit_of(cases)), **fields)


BASELINE_CASES = [
    case("t::a", TestOutcome.PASSED),
    case("t::b", TestOutcome.PASSED),
    case("t::c", TestOutcome.FAILED, "old failure"),
    case("t::d", TestOutcome.SKIPPED),
]


@pytest.mark.parametrize(
    ("after", "ok", "new", "lost"),
    [
        (BASELINE_CASES, True, [], []),
        ([*BASELINE_CASES[:2], case("t::c", TestOutcome.PASSED), BASELINE_CASES[3]], True, [], []),
        ([*BASELINE_CASES, case("t::e", TestOutcome.PASSED)], True, [], []),
        ([BASELINE_CASES[0], case("t::b", TestOutcome.FAILED, "boom"), *BASELINE_CASES[2:]], False, ["t::b"], ["t::b"]),
        ([BASELINE_CASES[0], *BASELINE_CASES[2:]], False, [], ["t::b"]),
        ([BASELINE_CASES[0], case("t::b", TestOutcome.SKIPPED), *BASELINE_CASES[2:]], False, [], ["t::b"]),
        ([*BASELINE_CASES, case("t::e", TestOutcome.ERROR, "new")], False, ["t::e"], []),
        ([*BASELINE_CASES[:3], case("t::d", TestOutcome.FAILED, "was skipped")], False, ["t::d"], []),
    ],
)
def test_suite_comparison(after: list[TestCaseResult], ok: bool, new: list[str], lost: list[str]) -> None:
    check = compare_suite(baseline_of(BASELINE_CASES), suite_exec(after), limit=20)

    assert (check.ok, check.new_failures, check.lost_passes, check.reason) == (ok, new, lost, None)
    assert check.baseline_passed == 2


def test_duplicate_test_ids_keep_the_worst_outcome() -> None:
    after = [*BASELINE_CASES, case("t::a", TestOutcome.FAILED, "second run")]

    check = compare_suite(baseline_of(BASELINE_CASES), suite_exec(after), limit=20)

    assert (check.ok, check.lost_passes, check.new_failures) == (False, ["t::a"], ["t::a"])


@pytest.mark.parametrize(
    ("result", "baseline_truncated", "reason"),
    [
        (suite_exec(BASELINE_CASES, timed_out=True), False, "timeout"),
        (suite_exec([], junit=JunitReport(state=ReportState.MISSING)), False, "report_missing"),
        (suite_exec([], junit=JunitReport(state=ReportState.TOO_LARGE)), False, "report_too_large"),
        (suite_exec(BASELINE_CASES), True, "not_comparable"),
        (suite_exec(BASELINE_CASES, junit=junit_of(BASELINE_CASES, total=9)), False, "not_comparable"),
        (suite_exec(BASELINE_CASES, exit_code=2), False, "pytest_exit_2"),
        (suite_exec([], exit_code=5), False, "pytest_exit_5"),
    ],
)
def test_suites_that_cannot_be_compared_fail(result: SessionExec, baseline_truncated: bool, reason: str) -> None:
    check = compare_suite(baseline_of(BASELINE_CASES, truncated=baseline_truncated), result, limit=20)

    assert (check.ok, check.reason) == (False, reason)
    assert regression_text(check, result) == f"The full test suite could not be compared with the baseline: {reason}."


def test_listed_tests_are_capped() -> None:
    before = [case(f"t::{index}", TestOutcome.PASSED) for index in range(30)]
    after = [case(f"t::{index}", TestOutcome.FAILED, "x") for index in range(30)]

    check = compare_suite(baseline_of(before), suite_exec(after), limit=5)

    assert len(check.new_failures) == len(check.lost_passes) == 5 and not check.ok


def test_regression_text_names_tests_and_shows_why() -> None:
    after = [BASELINE_CASES[0], case("t::b", TestOutcome.FAILED, "AssertionError: boom"), BASELINE_CASES[2]]
    result = suite_exec(after)

    text = regression_text(compare_suite(baseline_of(BASELINE_CASES), result, limit=20), result)

    assert "New failures: t::b" in text
    assert "t::b (failed):\nAssertionError: boom" in text
    assert "1 passed of 3 (the baseline had 2 passing)" in text


@pytest.mark.parametrize(
    ("result", "passes"),
    [
        (suite_exec([case("r::x", TestOutcome.PASSED)], exit_code=0), True),
        (suite_exec([case("r::x", TestOutcome.FAILED, "x")]), False),
        (suite_exec([case("r::x", TestOutcome.PASSED), case("r::y", TestOutcome.SKIPPED)], exit_code=0), False),
        (suite_exec([], exit_code=5), False),
        (suite_exec([case("r::x", TestOutcome.PASSED)], exit_code=0, timed_out=True), False),
        (suite_exec([], exit_code=0, junit=JunitReport(state=ReportState.INVALID)), False),
    ],
)
def test_repro_passes_only_when_every_test_passed(result: SessionExec, passes: bool) -> None:
    assert repro_passes(result) is passes
