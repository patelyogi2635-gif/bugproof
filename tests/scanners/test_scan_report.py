import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import Settings, agent_hard_limit_s, pipeline_budget_s
from app.core.errors import AppError, ErrorCode
from app.core.process import CappedBytes, ProcessResult
from app.sandbox.controller import build_repo_tar, container_name
from app.scanners.controller import (
    BANDIT_INI,
    RUFF_BIN,
    SCANNER_PYTHON,
    bandit_argv,
    build_scan_report,
    dedupe_and_cap,
    fingerprint,
    is_python_source,
    overall_status,
    read_tool_result,
    ruff_argv,
    ruff_severity,
    scan_summary_event,
)
from app.scanners.model import ScanStatus, ScanTool, Severity, ToolRun, ToolStatus
from tests.scanners.fakes import finding

JSON_FIXTURES = Path(__file__).parent / "fixtures" / "json"


def result(stdout: bytes = b"[]", exit_code: int = 0, timed_out: bool = False, total: int | None = None):
    return ProcessResult(
        exit_code=exit_code,
        stdout=CappedBytes(head=stdout, total_bytes=len(stdout) if total is None else total),
        stderr=CappedBytes(),
        timed_out=timed_out,
        duration_s=0.5,
    )


def test_fingerprint_is_stable_and_position_sensitive() -> None:
    first = fingerprint(ScanTool.RUFF, "B006", "a.py", 3)

    assert first == fingerprint(ScanTool.RUFF, "B006", "a.py", 3)
    assert len(first) == 32 and int(first, 16) >= 0
    assert first != fingerprint(ScanTool.RUFF, "B006", "a.py", 4)
    assert first != fingerprint(ScanTool.BANDIT, "B006", "a.py", 3)
    assert fingerprint(ScanTool.RUFF, "B006", "a.py", None) == fingerprint(ScanTool.RUFF, "B006", "a.py", None)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("F821", Severity.HIGH),
        ("F631", Severity.HIGH),
        ("E999", Severity.HIGH),
        ("PLE1142", Severity.HIGH),
        ("invalid-syntax", Severity.HIGH),
        ("B006", Severity.MEDIUM),
        ("F841", Severity.MEDIUM),
        ("PLW0120", Severity.MEDIUM),
        ("ASYNC230", Severity.MEDIUM),
        ("RUF006", Severity.MEDIUM),
        ("C901", Severity.LOW),
    ],
)
def test_ruff_severity(code: str, expected: Severity) -> None:
    assert ruff_severity(code) == expected


def test_dedupe_orders_by_severity_then_place_and_caps() -> None:
    found = [
        finding("B006", Severity.MEDIUM, "b.py", 9),
        finding("F821", Severity.HIGH, "z.py", 1),
        finding("B006", Severity.MEDIUM, "b.py", 9),
        finding("B007", Severity.LOW, "a.py", 1),
        finding("B006", Severity.MEDIUM, "a.py", 2),
        finding("F631", Severity.HIGH, "a.py", None),
    ]

    kept, total, by_severity = dedupe_and_cap(found, 3)

    assert total == 5
    assert [(f.rule_id, f.file_path, f.line) for f in kept] == [
        ("F631", "a.py", None),
        ("F821", "z.py", 1),
        ("B006", "a.py", 2),
    ]
    assert by_severity == {Severity.HIGH: 2, Severity.MEDIUM: 2, Severity.LOW: 1}


def test_report_counts_every_finding_but_stores_at_most_the_cap(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, scan_max_findings=2)
    found = [finding("B006", Severity.MEDIUM, f"m{i}.py", 1) for i in range(4)] + [finding("F821", Severity.HIGH)]
    runs = [ToolRun(tool=ScanTool.RUFF, status=ToolStatus.OK), ToolRun(tool=ScanTool.BANDIT, status=ToolStatus.OK)]

    report = build_scan_report("sha256:x", 7, [(runs[0], found), (runs[1], [])], settings)

    assert (report.status, report.files, report.total, report.stored, report.truncated) == (
        ScanStatus.OK,
        7,
        5,
        2,
        True,
    )
    assert [f.severity for f in report.findings] == [Severity.HIGH, Severity.MEDIUM]
    assert report.by_severity == {Severity.HIGH: 1, Severity.MEDIUM: 4, Severity.LOW: 0}


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([ToolStatus.OK, ToolStatus.OK], ScanStatus.OK),
        ([ToolStatus.OK, ToolStatus.TIMEOUT], ScanStatus.PARTIAL),
        ([ToolStatus.INVALID_OUTPUT, ToolStatus.OK], ScanStatus.PARTIAL),
        ([ToolStatus.FAILED, ToolStatus.OUTPUT_TOO_LARGE], ScanStatus.FAILED),
    ],
)
def test_overall_status(statuses: list[ToolStatus], expected: ScanStatus) -> None:
    runs = [ToolRun(tool=tool, status=status) for tool, status in zip(ScanTool, statuses, strict=True)]

    assert overall_status(runs) == expected


def test_tool_result_ok(settings: Settings) -> None:
    data = (JSON_FIXTURES / "ruff_planted.json").read_bytes()

    run, findings = read_tool_result(ScanTool.RUFF, result(data), settings)

    assert (run.status, run.exit_code, run.found, run.dropped) == (ToolStatus.OK, 0, 3, 0)
    assert len(findings) == 3


@pytest.mark.parametrize(
    ("process", "expected"),
    [
        (result(timed_out=True, exit_code=-9), ToolStatus.TIMEOUT),
        (result(exit_code=137), ToolStatus.TIMEOUT),
        (result(exit_code=124), ToolStatus.TIMEOUT),
        (result(b"[" * 10, total=9 * 1024 * 1024), ToolStatus.OUTPUT_TOO_LARGE),
        (result(exit_code=2), ToolStatus.FAILED),
        (result(b"oops"), ToolStatus.INVALID_OUTPUT),
    ],
    ids=["timed_out", "killed", "timeout_exit", "too_large", "failed", "invalid"],
)
def test_tool_result_problems(settings: Settings, process: ProcessResult, expected: ToolStatus) -> None:
    run, findings = read_tool_result(ScanTool.RUFF, process, settings)

    assert run.status == expected
    assert findings == []


def test_timed_out_tool_has_no_exit_code(settings: Settings) -> None:
    run, _ = read_tool_result(ScanTool.BANDIT, result(timed_out=True, exit_code=-9), settings)

    assert run.exit_code is None


def test_ruff_command_ignores_repository_config(settings: Settings) -> None:
    argv = ruff_argv(settings)

    assert argv[:4] == ["timeout", "-s", "KILL", "60"]
    assert argv[4] == RUFF_BIN and argv[-1] == "."
    assert {"--isolated", "--no-cache", "--exit-zero"} <= set(argv)
    assert argv[argv.index("--select") + 1] == ",".join(settings.scan_ruff_select)
    assert argv[argv.index("--output-format") + 1] == "json"


def test_ruff_command_without_ignores(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, scan_ruff_ignore=())

    assert "--ignore" not in ruff_argv(settings)


def test_bandit_command_is_isolated_and_uses_our_ini(settings: Settings) -> None:
    argv = bandit_argv(settings)

    assert argv[4:8] == [SCANNER_PYTHON, "-I", "-m", "bandit"]
    assert argv[argv.index("--ini") + 1] == BANDIT_INI
    assert argv[argv.index("--skip") + 1] == "B101,B404,B603"
    assert argv[argv.index("--confidence-level") + 1] == "medium"
    assert "--exit-zero" in argv and argv[-1] == "."


def test_summary_event_has_no_paths_or_messages(settings: Settings) -> None:
    runs = [ToolRun(tool=ScanTool.RUFF, status=ToolStatus.OK), ToolRun(tool=ScanTool.BANDIT, status=ToolStatus.FAILED)]
    report = build_scan_report(
        "sha256:x", 1, [(runs[0], [finding(file_path="secret/dir.py")]), (runs[1], [])], settings
    )

    event = scan_summary_event(report)

    assert event["tools"] == {"ruff": "ok", "bandit": "failed"}
    assert event["status"] == "partial" and event["total"] == 1
    assert "secret" not in json.dumps(event)


def test_python_source_filter() -> None:
    assert is_python_source("pkg/a.py")
    assert not is_python_source("README.md")
    assert not is_python_source("pkg/a.pyc")


def test_scan_tar_keeps_only_python_files_and_counts_only_them(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    for index in range(5):
        (repo / f"data{index}.txt").write_text("data", encoding="utf-8")
    settings = Settings(_env_file=None, workspace_root=tmp_path, max_files=2)

    assert build_repo_tar(repo, tmp_path / "scan.tar", settings, is_python_source) == 1
    with pytest.raises(AppError) as caught:
        build_repo_tar(repo, tmp_path / "all.tar", settings)
    assert caught.value.code == ErrorCode.REPO_LIMIT_EXCEEDED


def test_scan_container_name() -> None:
    run_id = uuid4()

    assert container_name(run_id, "ab12", "scan") == f"bugproof-sbx-{run_id}-ab12-scan"
    assert container_name(run_id, "ab12") == f"bugproof-sbx-{run_id}-ab12"
    for kind in ("Scan", "scan-x", "", "a" * 11):
        with pytest.raises(ValueError):
            container_name(run_id, "ab12", kind)


@pytest.mark.parametrize(
    "overrides",
    [
        {"scan_ruff_select": ()},
        {"scan_ruff_select": ("B;rm -rf /",)},
        {"scan_ruff_select": ("--fix",)},
        {"scan_ruff_ignore": ("b006",)},
        {"scan_bandit_skip": ("X101",)},
        {"scan_bandit_skip": ("B1011",)},
        {"scan_ruff_target_version": "py2"},
        {"scan_bandit_min_confidence": "all"},
        {"scan_tool_timeout_s": 400.0},
    ],
)
def test_bad_scan_settings_are_rejected(tmp_path: Path, overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, workspace_root=tmp_path, **overrides)


def test_budget_includes_the_scan(settings: Settings) -> None:
    assert pipeline_budget_s(settings) == 120 + 240 + 240 + 4 * 30 + 2 * 60 + 4 * 30 + agent_hard_limit_s(settings)
    assert pipeline_budget_s(settings) < settings.run_job_timeout_s
