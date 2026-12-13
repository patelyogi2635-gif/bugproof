import ast
import difflib
import re
import stat
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

from app.agent.model import CodeEdit, FixPatch, FixResult, PreparedPatch, SuiteCheck
from app.agent.prompts import REPRO_PREFIX
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.repomap.model import RepoMap
from app.repos.controller import is_test_path, normalize_repo_path, resolve_inside_repo
from app.sandbox.controller import safe_session_path
from app.sandbox.model import ReportState, SandboxReport, SessionExec, TestCaseResult, TestOutcome

CONFTEST = "conftest.py"
LINE_NUMBER_PREFIX = re.compile(r"^\s*\d+\| ?")
DETECTION_NAMES = frozenset({"pytest", "_pytest"})
DETECTION_ATTRIBUTES = frozenset(
    {
        ("sys", "_getframe"),
        ("sys", "settrace"),
        ("sys", "setprofile"),
        ("inspect", "currentframe"),
        ("inspect", "stack"),
    }
)
DETECTION_WORDS = ("pytest", "bugproof")
SUITE_OK_EXITS = frozenset({0, 1})
FAILING = frozenset({TestOutcome.FAILED, TestOutcome.ERROR})
OUTCOME_RANK = {TestOutcome.FAILED: 0, TestOutcome.ERROR: 0, TestOutcome.SKIPPED: 1, TestOutcome.PASSED: 2}
SHOWN_CHARS = 120
LITERAL_NODES = (ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.UnaryOp)
MIN_HARDCODED_ITEMS = 2
MIN_HARDCODED_CHARS = 3
REGRESSION_DETAILS = 5
REGRESSION_DETAIL_CHARS = 600


def root_name(node: ast.AST) -> str | None:
    """Find the name an attribute chain starts from, for example ``pytest`` in ``pytest.mark.skip``.

    Args:
        node: Expression.

    Returns:
        The root name, or None when it does not start from a name.
    """
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def shorten_text(text: str, max_chars: int = SHOWN_CHARS) -> str:
    """Cut text for a one-line message.

    Args:
        text: Any text.
        max_chars: Longest result.

    Returns:
        The text, or its start and an ellipsis.
    """
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def patch_path_problem(path: str, repo_map: RepoMap) -> str | None:
    """Check that the fixer may change a file: a plain non-test ``.py`` file the repo map knows.

    Test files, ``conftest.py`` and the repro tests are forbidden, so a fix can never pass by weakening the proof.

    Args:
        path: Repository-relative path from the model.
        repo_map: Repository map.

    Returns:
        A problem text, or None when the file may be changed.
    """
    if not safe_session_path(path) or not path.endswith(".py"):
        return f"{shorten_text(path)}: not an allowed source path"
    name = path.split("/")[-1]
    if name == CONFTEST or name.startswith(REPRO_PREFIX):
        return f"{path}: conftest.py and the repro test cannot be changed"
    outline = next((item for item in repo_map.files if item.path == path), None)
    if outline is None:
        return f"{path}: not a source file of the repository map"
    if outline.is_test or is_test_path(PurePosixPath(path)):
        return f"{path}: test files cannot be changed"
    return None


def read_source(repo_dir: Path, path: str, settings: Settings) -> str | None:
    """Read a source file of the checkout as exact UTF-8 text, newlines kept (blocking).

    Args:
        repo_dir: Checked-out repository.
        path: Repository-relative path, already checked by ``patch_path_problem``.
        settings: Application settings (``repomap_max_file_bytes``).

    Returns:
        The text, or None when the file is missing, not regular, too large, binary or not valid UTF-8.
    """
    try:
        target = resolve_inside_repo(repo_dir, path)
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > settings.repomap_max_file_bytes:
            return None
        data = target.read_bytes()
        if b"\x00" in data:
            return None
        return data.decode("utf-8")
    except (AppError, OSError, UnicodeDecodeError):
        return None


def strip_line_numbers(text: str) -> str:
    """Remove ``read_file`` line-number prefixes when every non-blank line carries one (a common copy mistake).

    Args:
        text: Search or replace text.

    Returns:
        The text without prefixes, or unchanged when not every line has one.
    """
    lines = text.split("\n")
    filled = [line for line in lines if line.strip()]
    if not filled or not all(LINE_NUMBER_PREFIX.match(line) for line in filled):
        return text
    return "\n".join(LINE_NUMBER_PREFIX.sub("", line, count=1) for line in lines)


def apply_edit(text: str, edit: CodeEdit, index: int) -> tuple[str, str | None]:
    """Apply one search/replace edit to LF-normalized text; the search text must occur exactly once.

    Args:
        text: Current file text with LF newlines.
        edit: The edit.
        index: 1-based position of the edit, for messages.

    Returns:
        The new text and None, or the unchanged text and a problem.
    """
    search = edit.search.replace("\r\n", "\n")
    replace = edit.replace.replace("\r\n", "\n")
    count = text.count(search)
    if count == 0:
        stripped = strip_line_numbers(search)
        if stripped != search:
            search, replace = stripped, strip_line_numbers(replace)
            count = text.count(search)
    if count == 0:
        return text, f"edit {index}: the search text was not found in {edit.file}; copy it exactly from the code"
    if count > 1:
        return text, f"edit {index}: the search text occurs {count} times in {edit.file}; include more lines"
    return text.replace(search, replace, 1), None


def edit_problems(patch: FixPatch, settings: Settings) -> list[str]:
    """Check a patch against the size caps before touching any file.

    Args:
        patch: The fixer's patch.
        settings: Application settings (``agent_fix_max_edits``, ``agent_fix_max_files``,
            ``agent_fix_max_edit_chars``).

    Returns:
        Problems found; empty when the patch is within limits.
    """
    problems: list[str] = []
    if len(patch.edits) > settings.agent_fix_max_edits:
        problems.append(f"at most {settings.agent_fix_max_edits} edits are allowed")
    if len({edit.file for edit in patch.edits}) > settings.agent_fix_max_files:
        problems.append(f"at most {settings.agent_fix_max_files} files may change")
    for index, edit in enumerate(patch.edits, start=1):
        if max(len(edit.search), len(edit.replace)) > settings.agent_fix_max_edit_chars:
            problems.append(
                f"edit {index}: search and replace must each be at most {settings.agent_fix_max_edit_chars} characters"
            )
        if edit.search == edit.replace:
            problems.append(f"edit {index}: search and replace are the same")
    return problems


def unified_diff(path: str, before: str, after: str) -> str:
    """Show one file's change as a unified diff with ``a/`` and ``b/`` headers.

    Args:
        path: Repository-relative path.
        before: Text before the change (LF newlines).
        after: Text after it.

    Returns:
        Diff text; every line ends with a newline.
    """
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), fromfile=f"a/{path}", tofile=f"b/{path}"
    )
    return "".join(line if line.endswith("\n") else line + "\n" for line in lines)


def count_changed_lines(diff: str) -> int:
    """Count added and removed lines in a unified diff, headers excluded.

    Args:
        diff: Diff text.

    Returns:
        Number of ``+`` and ``-`` lines.
    """
    return sum(
        1
        for line in diff.splitlines()
        if line[:1] in ("+", "-") and not line.startswith("+++ ") and not line.startswith("--- ")
    )


def parse_or_empty(text: str) -> ast.Module:
    """Parse code, or give an empty module when it does not parse.

    Args:
        text: Python source.

    Returns:
        The module.
    """
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ast.Module(body=[], type_ignores=[])


def detection_markers(tree: ast.AST) -> Counter[str]:
    """Count constructs a patch could use to notice it runs under a test instead of fixing the logic.

    Args:
        tree: Parsed code.

    Returns:
        Marker text to count: pytest names and imports, frame and trace inspection, strings naming pytest or BugProof.
    """
    found: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in DETECTION_NAMES:
            found[node.id] += 1
        elif isinstance(node, ast.Attribute) and (root_name(node.value), node.attr) in DETECTION_ATTRIBUTES:
            found[f"{root_name(node.value)}.{node.attr}"] += 1
        elif isinstance(node, ast.Import):
            found.update(f"import {alias.name}" for alias in node.names if alias.name.split(".")[0] in DETECTION_NAMES)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in DETECTION_NAMES:
            found[f"import {node.module}"] += 1
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and any(word in node.value.lower() for word in DETECTION_WORDS)
        ):
            found[f"text {shorten_text(node.value, 40)!r}"] += 1
    return found


def literal_value(node: ast.AST) -> tuple[bool, Any]:
    """Evaluate a literal expression node (constant, container of constants, negative number).

    Args:
        node: Any node.

    Returns:
        ``(True, value)`` for a literal, else ``(False, None)``.
    """
    if not isinstance(node, LITERAL_NODES):
        return False, None
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None


def is_trivial(value: Any) -> bool:
    """Tell whether a literal is too common to suggest special-casing (None, booleans, -1/0/1, empty or 1 character).

    Args:
        value: Literal value.

    Returns:
        True for values a correct fix often uses.
    """
    if value is None or value is Ellipsis or isinstance(value, bool):
        return True
    if isinstance(value, int | float | complex):
        return abs(value) <= 1
    if isinstance(value, str | bytes):
        return len(value) <= 1
    if isinstance(value, list | tuple | set | frozenset | dict):
        return len(value) == 0
    return True


def literal_counts(tree: ast.AST) -> tuple[Counter[str], dict[str, Any]]:
    """Count the non-trivial literals in code, nested ones included.

    Args:
        tree: Parsed code or one expression.

    Returns:
        Count per literal repr, and the value per repr.
    """
    counts: Counter[str] = Counter()
    values: dict[str, Any] = {}
    for node in ast.walk(tree):
        found, value = literal_value(node)
        if found and not is_trivial(value):
            key = repr(value)
            counts[key] += 1
            values[key] = value
    return counts, values


def looks_hardcoded(value: Any) -> bool:
    """Tell whether a literal is specific enough that adding it anywhere suggests a hardcoded answer.

    Args:
        value: Literal value.

    Returns:
        True for containers with at least two items and strings of at least three characters.
    """
    if isinstance(value, list | tuple | set | frozenset | dict):
        return len(value) >= MIN_HARDCODED_ITEMS
    return isinstance(value, str) and len(value) >= MIN_HARDCODED_CHARS


def compare_texts(tree: ast.AST) -> Counter[str]:
    """Count comparisons in code by their source text.

    Args:
        tree: Parsed code.

    Returns:
        Count per unparsed comparison.
    """
    return Counter(ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Compare))


def special_case_warnings(before: ast.AST, after: ast.AST, repro: ast.AST) -> list[str]:
    """Flag a patch that may special-case the repro test's input instead of fixing the logic.

    Two signals, both relative to the code before the patch: a new comparison that involves a non-trivial value
    from the repro test (``if items == [1, 2, 3]``, ``len(items) == 5``), and a new specific literal copied from the
    repro test (a hardcoded expected result). These are review hints, not proof: a correct fix of an edge case can
    compare with a value the test also uses, and a special case built from values the test does not spell out is
    not seen.

    Args:
        before: The file before the patch.
        after: The file after the patch.
        repro: The repro test.

    Returns:
        Warning texts, empty when nothing looks special-cased.
    """
    repro_values = set(literal_counts(repro)[0])
    if not repro_values:
        return []
    warnings: list[str] = []
    reported: set[str] = set()
    shown: set[str] = set()
    new_compares = compare_texts(after) - compare_texts(before)
    for node in ast.walk(after):
        if not isinstance(node, ast.Compare):
            continue
        text = ast.unparse(node)
        if text not in new_compares or text in reported:
            continue
        hits = sorted(set(literal_counts(node)[0]) & repro_values, key=lambda key: (-len(key), key))
        if hits:
            reported.add(text)
            shown.update(hits)
            warnings.append(
                f"new comparison with the repro test's value {shorten_text(hits[0], 60)}: {shorten_text(text)}"
            )
    before_counts, _ = literal_counts(before)
    after_counts, values = literal_counts(after)
    hardcoded: list[str] = []
    for key in sorted(after_counts - before_counts, key=lambda key: (-len(key), key)):
        if key not in repro_values or key in shown or not looks_hardcoded(values[key]):
            continue
        if any(key in outer for outer in hardcoded):
            continue
        hardcoded.append(key)
        warnings.append(f"adds the repro test's value {shorten_text(key, 60)} as a literal")
    return warnings


def normalize_patch(patch: FixPatch) -> tuple[FixPatch, list[str]]:
    """Normalize every edit's file path with ``normalize_repo_path``, so the patch reads the same on every OS.

    Args:
        patch: The fixer's patch.

    Returns:
        The patch with normalized paths, and a problem for each path that is not a plain repository path.
    """
    edits: list[CodeEdit] = []
    problems: list[str] = []
    for edit in patch.edits:
        path = normalize_repo_path(edit.file)
        if path is None:
            problems.append(f"{shorten_text(edit.file)}: not an allowed source path")
            continue
        edits.append(edit.model_copy(update={"file": path}))
    return patch.model_copy(update={"edits": edits or patch.edits}), problems


def prepare_patch(
    repo_dir: Path, repo_map: RepoMap, current: dict[str, str], patch: FixPatch, repro_code: str, settings: Settings
) -> PreparedPatch:
    """Validate and apply a fixer patch on the host, without running anything (blocking: reads files).

    Order: size caps, allowed paths, readable UTF-8 sources, each edit's search text found exactly once (applied in
    order, on top of earlier accepted fixes in ``current``), a real change, every changed file parses, no test-run
    detection, changed lines within ``agent_fix_max_diff_lines``. CRLF files are edited as LF and written back as
    CRLF. Special-case warnings never block the patch.

    Args:
        repo_dir: Checked-out repository (the original files).
        repo_map: Repository map.
        current: Files already changed by earlier accepted fixes (path to text).
        patch: The fixer's patch.
        repro_code: The repro test the patch must make pass.
        settings: Application settings.

    Returns:
        The changed files with their diff and warnings, or the problems that refused the patch.
    """
    patch, problems = normalize_patch(patch)
    problems += edit_problems(patch, settings)
    paths = list(dict.fromkeys(edit.file for edit in patch.edits))
    if not problems:
        problems = [problem for path in paths if (problem := patch_path_problem(path, repo_map)) is not None]
    if problems:
        return PreparedPatch(problems=problems)
    originals: dict[str, str] = {}
    crlf: dict[str, bool] = {}
    for path in paths:
        text = current[path] if path in current else read_source(repo_dir, path, settings)
        if text is None:
            problems.append(f"{path}: cannot be read as UTF-8 text")
            continue
        crlf[path] = "\r\n" in text
        originals[path] = text.replace("\r\n", "\n")
    if problems:
        return PreparedPatch(problems=problems)
    texts = dict(originals)
    for index, edit in enumerate(patch.edits, start=1):
        texts[edit.file], problem = apply_edit(texts[edit.file], edit, index)
        if problem is not None:
            problems.append(problem)
    changed = [path for path in paths if texts[path] != originals[path]]
    if problems or not changed:
        return PreparedPatch(problems=problems or ["the patch changes nothing"])
    repro_tree = parse_or_empty(repro_code)
    warnings: list[str] = []
    diff = ""
    for path in changed:
        try:
            after = ast.parse(texts[path])
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            line = getattr(exc, "lineno", None)
            problems.append(f"{path}: syntax error on line {line}: {getattr(exc, 'msg', 'cannot be parsed')}")
            continue
        before = parse_or_empty(originals[path])
        markers = detection_markers(after) - detection_markers(before)
        if markers:
            problems.append(f"{path}: the patch must not detect the test run ({', '.join(sorted(markers))})")
        warnings += [f"{path}: {warning}" for warning in special_case_warnings(before, after, repro_tree)]
        diff += unified_diff(path, originals[path], texts[path])
    changed_lines = count_changed_lines(diff)
    if changed_lines > settings.agent_fix_max_diff_lines:
        problems.append(f"the patch changes {changed_lines} lines; at most {settings.agent_fix_max_diff_lines}")
    if problems:
        return PreparedPatch(problems=problems, diff=diff, changed_lines=changed_lines)
    files = {path: texts[path].replace("\n", "\r\n") if crlf[path] else texts[path] for path in changed}
    return PreparedPatch(files=files, edits=patch.edits, diff=diff, changed_lines=changed_lines, warnings=warnings)


def rebuild_applied(repo_dir: Path, repo_map: RepoMap, fixes: list[FixResult], settings: Settings) -> dict[str, str]:
    """Re-apply stored accepted fixes in their original order, so a retried attempt continues on the same files.

    Args:
        repo_dir: Checked-out repository.
        repo_map: Repository map.
        fixes: Accepted fixes, in the order they were applied.
        settings: Application settings.

    Returns:
        Changed files, path to text.

    Raises:
        AppError: INTERNAL_ERROR when a stored fix no longer applies (the checkout is the same commit, so this is a
            programming error).
    """
    applied: dict[str, str] = {}
    for fix in fixes:
        prepared = prepare_patch(
            repo_dir, repo_map, applied, FixPatch(edits=fix.edits, rationale="resume"), "", settings
        )
        if prepared.problems:
            raise AppError(ErrorCode.INTERNAL_ERROR, "A stored fix no longer applies", {"seq": fix.seq})
        applied.update(prepared.files)
    return applied


def repro_passes(result: SessionExec) -> bool:
    """Tell whether the repro tests all passed after a patch.

    Args:
        result: Session run of the repro tests.

    Returns:
        True when pytest exited 0 with a report in which every collected test passed.
    """
    junit = result.junit
    return (
        not result.timed_out
        and result.exit_code == 0
        and junit.state == ReportState.OK
        and junit.total > 0
        and junit.passed == junit.total
    )


def outcome_by_test(tests: list[TestCaseResult]) -> dict[str, TestOutcome]:
    """Index test outcomes by ID, keeping the worst outcome when an ID repeats.

    Args:
        tests: Test cases.

    Returns:
        Test ID to outcome.
    """
    outcomes: dict[str, TestOutcome] = {}
    for case in tests:
        known = outcomes.get(case.nodeid)
        if known is None or OUTCOME_RANK[case.outcome] < OUTCOME_RANK[known]:
            outcomes[case.nodeid] = case.outcome
    return outcomes


def compare_suite(baseline: SandboxReport, result: SessionExec, limit: int) -> SuiteCheck:
    """Compare the full suite after a patch with the baseline: no new failures, and every test that passed before
    must still pass (a test that now skips or disappeared counts as lost).

    Args:
        baseline: The repository's own test run before any change.
        result: The suite run with the patch.
        limit: Most test IDs listed per kind.

    Returns:
        The check; ``ok`` only when the suite could be compared and nothing regressed.
    """
    junit = result.junit
    counts = {
        "total": junit.total,
        "passed": junit.passed,
        "failed": junit.failed,
        "errors": junit.errors,
        "skipped": junit.skipped,
        "baseline_passed": baseline.passed,
    }
    reason: str | None = None
    if result.timed_out:
        reason = "timeout"
    elif junit.state != ReportState.OK:
        reason = f"report_{junit.state.value}"
    elif baseline.tests_truncated or junit.truncated:
        reason = "not_comparable"
    elif result.exit_code not in SUITE_OK_EXITS:
        reason = f"pytest_exit_{result.exit_code}"
    if reason is not None:
        return SuiteCheck(ok=False, reason=reason, **counts)
    before = outcome_by_test(baseline.tests)
    after = outcome_by_test(junit.tests)
    lost = sorted(
        test
        for test, outcome in before.items()
        if outcome == TestOutcome.PASSED and after.get(test) != TestOutcome.PASSED
    )
    new = sorted(test for test, outcome in after.items() if outcome in FAILING and before.get(test) not in FAILING)
    return SuiteCheck(ok=not lost and not new, lost_passes=lost[:limit], new_failures=new[:limit], **counts)


def regression_text(check: SuiteCheck, result: SessionExec) -> str:
    """Explain a failed suite check to the fixer: what regressed and, for a few tests, why.

    Args:
        check: The failed check.
        result: The suite run.

    Returns:
        Text for the next attempt.
    """
    if check.reason is not None:
        return f"The full test suite could not be compared with the baseline: {check.reason}."
    details = {case.nodeid: case for case in result.junit.tests}
    lines = [
        f"The full test suite regressed: {check.passed} passed of {check.total} "
        f"(the baseline had {check.baseline_passed} passing)."
    ]
    if check.new_failures:
        lines.append("New failures: " + ", ".join(check.new_failures))
    if check.lost_passes:
        lines.append("Passed before, not passing now: " + ", ".join(check.lost_passes))
    for test in [*check.new_failures, *check.lost_passes][:REGRESSION_DETAILS]:
        case = details.get(test)
        if case is None:
            lines.append(f"{test}: missing from the run")
        elif case.outcome != TestOutcome.PASSED:
            text = (case.details or case.message or "")[-REGRESSION_DETAIL_CHARS:]
            lines.append(f"{test} ({case.outcome.value}):\n{text}")
    return "\n".join(lines)
