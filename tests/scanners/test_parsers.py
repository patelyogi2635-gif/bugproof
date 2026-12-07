import json
from pathlib import Path

import pytest

from app.core.config import Settings
from app.scanners.controller import normalize_path, parse_bandit, parse_ruff
from app.scanners.model import ScanTool, Severity

JSON_FIXTURES = Path(__file__).parent / "fixtures" / "json"
RUFF_PLANTED = (JSON_FIXTURES / "ruff_planted.json").read_bytes()
BANDIT_PLANTED = (JSON_FIXTURES / "bandit_planted.json").read_bytes()


def ruff_item(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "code": "B006",
        "name": "mutable-argument-default",
        "message": "Do not use mutable data structures for argument defaults",
        "filename": "/work/repo/pkg/a.py",
        "location": {"row": 4, "column": 27},
    }
    return {**item, **overrides}


def bandit_item(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "test_id": "B602",
        "test_name": "subprocess_popen_with_shell_equals_true",
        "filename": "./pkg/a.py",
        "line_number": 18,
        "issue_severity": "HIGH",
        "issue_confidence": "HIGH",
        "issue_text": "subprocess call with shell=True identified, security issue.",
        "issue_cwe": {"id": 78, "link": "https://cwe.mitre.org/data/definitions/78.html"},
        "code": "18 secret_source_line()\n",
    }
    return {**item, **overrides}


def as_bytes(value: object) -> bytes:
    return json.dumps(value).encode()


def test_real_ruff_output_of_the_planted_repo(settings: Settings) -> None:
    parsed = parse_ruff(RUFF_PLANTED, settings)

    assert parsed.dropped == 0
    assert [(f.rule_id, f.severity, f.file_path, f.line) for f in parsed.findings] == [
        ("B006", Severity.MEDIUM, "app_code.py", 4),
        ("F821", Severity.HIGH, "app_code.py", 10),
        ("F631", Severity.HIGH, "app_code.py", 14),
    ]
    assert parsed.findings[1].title == "Undefined name `missing_offset`"
    assert parsed.findings[1].details == {"column": 26, "rule_name": "undefined-name"}


def test_real_bandit_output_of_the_planted_repo(settings: Settings) -> None:
    parsed = parse_bandit(BANDIT_PLANTED, settings)

    assert parsed.dropped == 0
    assert [(f.rule_id, f.severity, f.file_path, f.line) for f in parsed.findings] == [
        ("B602", Severity.HIGH, "app_code.py", 18),
        ("B506", Severity.MEDIUM, "app_code.py", 24),
        ("B307", Severity.MEDIUM, "app_code.py", 28),
    ]
    assert all(f.tool == ScanTool.BANDIT for f in parsed.findings)
    assert parsed.findings[0].details == {
        "confidence": "high",
        "cwe": 78,
        "rule_name": "subprocess_popen_with_shell_equals_true",
    }


def test_bandit_code_snippets_and_metrics_are_never_kept(settings: Settings) -> None:
    data = as_bytes({"results": [bandit_item()], "metrics": {"../../etc/passwd": {"loc": 1}}})

    [finding] = parse_bandit(data, settings).findings

    assert "secret_source_line" not in finding.model_dump_json()


@pytest.mark.parametrize(
    ("parser", "data"),
    [(parse_ruff, b"[]"), (parse_bandit, b'{"results": [], "errors": []}')],
)
def test_empty_output_gives_no_findings(settings: Settings, parser, data: bytes) -> None:
    parsed = parser(data, settings)

    assert (parsed.findings, parsed.dropped) == ([], 0)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not json",
        RUFF_PLANTED[: len(RUFF_PLANTED) // 2],
        b"\xff\xfe\x00garbage",
        b"[" * 200_000 + b"]" * 200_000,
        b"{}",
        b'"text"',
        b"null",
    ],
    ids=["empty", "text", "truncated", "bad_utf8", "deep_nesting", "object", "string", "null"],
)
def test_unusable_ruff_output_is_rejected(settings: Settings, data: bytes) -> None:
    with pytest.raises(ValueError):
        parse_ruff(data, settings)


@pytest.mark.parametrize(
    "data",
    [b"[]", b"{}", b'{"results": {}}', b'{"results": null}', BANDIT_PLANTED[:100], b"{" * 200_000],
    ids=["list", "no_results", "results_object", "results_null", "truncated", "deep_nesting"],
)
def test_unusable_bandit_output_is_rejected(settings: Settings, data: bytes) -> None:
    with pytest.raises(ValueError):
        parse_bandit(data, settings)


@pytest.mark.parametrize(
    "bad",
    [
        {"location": {"row": "4"}},
        {"location": {"row": True}},
        {"filename": 5},
        {"message": None},
        {"code": 6},
        {"filename": "/etc/passwd"},
        {"filename": "/work/repo/../etc/passwd"},
        {"filename": "../outside.py"},
        {"filename": "/work/repo/a\x00.py"},
        {"code": "B6 02"},
        {"code": "../../x"},
        {"code": "B" * 41},
    ],
)
def test_bad_ruff_entries_are_dropped_and_counted(settings: Settings, bad: dict[str, object]) -> None:
    data = as_bytes([ruff_item(), ruff_item(**bad), "not an object", ruff_item(code="F821")])

    parsed = parse_ruff(data, settings)

    assert [f.rule_id for f in parsed.findings] == ["B006", "F821"]
    assert parsed.dropped == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"line_number": "18"},
        {"line_number": False},
        {"issue_severity": None},
        {"test_id": ["B602"]},
        {"filename": "/abs/elsewhere.py"},
        {"filename": "./a/../../b.py"},
    ],
)
def test_bad_bandit_entries_are_dropped_and_counted(settings: Settings, bad: dict[str, object]) -> None:
    data = as_bytes({"results": [bandit_item(), bandit_item(**bad)]})

    parsed = parse_bandit(data, settings)

    assert len(parsed.findings) == 1
    assert parsed.dropped == 1


@pytest.mark.parametrize("row", [0, -3, 2**40])
def test_implausible_line_is_kept_as_unknown(settings: Settings, row: int) -> None:
    [finding] = parse_ruff(as_bytes([ruff_item(location={"row": row, "column": 0})]), settings).findings

    assert finding.line is None
    assert "column" not in finding.details


def test_missing_ruff_code_counts_as_a_syntax_error(settings: Settings) -> None:
    [finding] = parse_ruff(as_bytes([ruff_item(code=None, name=None, location=None)]), settings).findings

    assert (finding.rule_id, finding.severity, finding.line) == ("invalid-syntax", Severity.HIGH, None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("HIGH", Severity.HIGH), ("medium", Severity.MEDIUM), ("LOW", Severity.LOW), ("UNDEFINED", Severity.LOW)],
)
def test_bandit_severity_mapping(settings: Settings, raw: str, expected: Severity) -> None:
    [finding] = parse_bandit(as_bytes({"results": [bandit_item(issue_severity=raw)]}), settings).findings

    assert finding.severity == expected


def test_unknown_bandit_confidence_and_odd_cwe_are_left_out(settings: Settings) -> None:
    item = bandit_item(issue_confidence="certain", issue_cwe={"id": -1}, test_name="has spaces")

    [finding] = parse_bandit(as_bytes({"results": [item]}), settings).findings

    assert finding.details == {}


def test_messages_are_cleaned_and_capped(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, scan_max_message_chars=50)
    message = "\x1b[31mred\x07 " + "x" * 500

    [finding] = parse_ruff(as_bytes([ruff_item(message=message)]), settings).findings

    assert "\x1b" not in finding.title and "\x07" not in finding.title
    assert len(finding.title) == 50


def test_empty_message_falls_back_to_the_rule(settings: Settings) -> None:
    [finding] = parse_ruff(as_bytes([ruff_item(message="\x00\x01")]), settings).findings

    assert finding.title == "B006"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/work/repo/pkg/a.py", "pkg/a.py"),
        ("./pkg/a.py", "pkg/a.py"),
        ("a.py", "a.py"),
        ("/work/repo", None),
        ("/work/repo/", None),
        ("/work/repository/a.py", None),
        ("/etc/passwd", None),
        ("../a.py", None),
        ("./a/./b.py", None),
        ("a//b.py", None),
        ("a\\b.py", None),
        ("a\nb.py", None),
        ("", None),
        ("./", None),
        ("a/" * 300 + "b.py", None),
        ("x" * 5000, None),
    ],
)
def test_normalize_path(raw: str, expected: str | None) -> None:
    assert normalize_path(raw) == expected
