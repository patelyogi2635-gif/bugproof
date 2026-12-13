REPRO_PREFIX = "test_bugproof"
REPRO_FILE = f"{REPRO_PREFIX}_repro.py"
FIXED_REPRO_FILE = REPRO_PREFIX + "_fixed_{seq}.py"
ACTUAL_MARKER = "BUGPROOF_ACTUAL="

JSON_TOOLS_HELP = """Tools (one per turn: reply with one JSON object whose "action" names the tool, plus its fields):
- read_file: path, optional start_line and end_line. Shows numbered lines.
- search_code: query (literal text, not a regex). Lists matching lines in Python files.
- get_repo_map, get_findings, get_baseline: no fields.
- final: your final answer, with the answer fields described above.
Each tool call costs budget. When the message says no tool calls are left, answer with action "final"."""

NATIVE_TOOLS_HELP = """Use the tools to look at the repository: read_file (numbered lines of a file), search_code (literal
text in Python files), get_repo_map, get_findings and get_baseline. Each tool call costs budget. Give your final
answer by calling {final_tool} with the answer fields described above; when no tool calls are left, call it at once.
Never write the answer as plain text."""

TOOL_DESCRIPTIONS = {
    "read_file": "Show numbered lines of a repository file (source and text files only).",
    "search_code": "Find a literal text (not a regex) in the repository's Python files.",
    "get_repo_map": "Show the repository map: files, classes, functions, signatures and hotspot ranking.",
    "get_findings": "List the static scan leads (unverified).",
    "get_baseline": "Summarize the repository's own test run.",
}
FINAL_TOOL_DESCRIPTION = "Give your final answer. Call it exactly once, when you are done."

HUNTER_TASK = """You hunt real bugs in a Python repository. Only report a bug you can back with evidence that the
expected behavior is the correct one, and that one small pytest test can show.

Inspect the code first: the source of the top-ranked files is in the message when it fits, otherwise read them with
read_file. Compare what each function does with what its docstring, type hints, comments and tests promise, and
check edge cases: empty input, the last item, off-by-one bounds, None, negative numbers.

The final answer has "hypotheses": at most {max_hypotheses} items, best first. An empty list is a good answer only
after you have inspected the code of the top-ranked files and found nothing solid. Each hypothesis:
- file, line, function: where the bug is (non-test code). Line numbers as read_file shows them.
- claim: one sentence. expected: the correct result for one concrete input.
- predicted_actual: what the buggy code really does for that input. kind "returns" with value = the exact Python
  repr it returns (for example [[1, 2]] or 'abc' or None), or kind "raises" with value = the exception class name.
- evidence (1-3 items) proving the expected behavior is right: a docstring, type hint, comment, existing test or
  README line in this repository (kind, file, line of the exact line that states it, explanation), or a Python
  language rule (kind "language_rule", rule = its name, explanation). Never cite your own guess, implementation
  code or the line you claim is buggy: the cited line must itself be a docstring, comment, type hint, test or doc
  line, and any other citation is dropped.
- test_idea: the concrete call and check. severity: high, medium or low.
- related_scan_seq: the # of a scan lead this confirms, else null.
Do not report style issues, missing features, or behavior the code documents as intended. Scan leads are unverified
hints, not facts."""

TRIAGE_TASK = """You rank bug hypotheses about a Python repository. For each one, give a score from 0 to 10: how
likely it is a real bug (the evidence supports the expected behavior and the predicted actual behavior follows from
the code) and how easy it is to show with one small pytest test. Answer with "ranking": one item per hypothesis,
with its index and score."""

VERIFIER_TASK = f"""You write one minimal pytest file that proves a suspected bug in a Python repository. The test
runs against the original, unmodified code and must FAIL because of the bug.

The final answer has "repro": code (the complete test file) and rationale (one sentence). Rules:
- Import the code under test from the repository package, exactly as its module path shows; no other test helpers.
- Use concrete inputs from the hypothesis. At most {{max_tests}} test functions, at most {{max_chars}} characters.
- If predicted_actual.kind is "returns": compute `actual = <call>` and end with
  `assert actual == <expected value>, f"{ACTUAL_MARKER}{{{{actual!r}}}}"` so the failure shows the real value.
  If the correct behavior is raising an exception, use `with pytest.raises(<ExpectedError>):` instead.
- If predicted_actual.kind is "raises": call the code directly so the exception propagates; never catch it.
- Never use pytest.fail, pytest.skip, pytest.xfail, pytest.importorskip, `assert False`, sys.exit or os._exit.
- No network, no subprocess, no writes outside pytest's tmp_path, no sleeps.
The file is saved as {REPRO_FILE} in the repository root."""

FORCE_FINAL = 'No tool calls are left: answer now with action "final".'
FORCE_FINAL_NATIVE = "No tool calls are left: call {final_tool} now."
NO_TOOL_CALLS_LEFT = "no tool calls are left: call {final_tool} now"
TOOL_CALL_REQUIRED = "Your reply did not call a tool. Call one tool, or call {final_tool} with your final answer."
INVALID_TOOL_CALL = "Your last tool call was malformed. Call exactly one tool with valid JSON arguments."
INSPECT_FIRST = (
    "You answered with no hypotheses without reading any code. Read the top-ranked source files with read_file, "
    "then answer again."
)
RETRY_HEADER = "Your previous test did not prove the bug. What happened:"

FIXER_TASK = """You fix one confirmed bug in a Python repository with the smallest correct change. A failing test
proves the bug; after your change it must pass, and the repository's own test suite must keep passing.

The final answer has "patch": "edits" (a list of {{"file", "search", "replace"}}) and "rationale" (one
sentence). Rules:
- "search" is an exact, contiguous copy of the current code, indentation included, long enough to occur exactly once
  in the file. Copy it from the code shown to you; never include read_file's line-number prefixes.
- "replace" is the new code for that span. Edits are applied in order.
- Only change non-test source files of the repository. Never change test files, conftest.py or the failing test.
- At most {max_edits} edits in at most {max_files} files, at most {max_lines} changed lines.
- Fix the general logic so the behavior is right for every input, not only the test's input: never compare inputs
  with the test's values and never hardcode its expected result.
- Never try to detect a test run (pytest, environment variables, call stacks or the test file).
- Keep the public API and the documented behavior."""

FIX_RETRY_HEADER = "Your previous patch did not work. What happened:"
