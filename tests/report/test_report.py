import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from app.agent.model import AgentPhase, AgentSummary, StopReason
from app.core.config import Settings
from app.report.controller import build_report, code_block, code_span, md_text, render_report_markdown
from app.report.model import ReportRow
from app.runs.model import FindingSource, FindingStatus, RunRecord, RunStatus
from app.sandbox.model import BaselineStatus, SandboxReport, StoredBaseline
from tests.agent.fakes import CHUNK_HYPOTHESIS, CHUNK_REPRO, WRONG_EXPECTATION_HYPOTHESIS, hypothesis_with

RUN_ID = UUID("00000000-0000-0000-0000-0000000000aa")
NOW = datetime(2026, 12, 12, tzinfo=UTC)
DIFF = (
    "--- a/seeded/chunks.py\n+++ b/seeded/chunks.py\n@@ -12,4 +12,4 @@\n"
    "-    return [items[start : start + size] for start in range(0, len(items) - size + 1, size)]\n"
    "+    return [items[start : start + size] for start in range(0, len(items), size)]\n"
)
CITED = {
    "kind": "docstring",
    "file": "seeded/chunks.py",
    "line": 4,
    "explanation": "The docstring says no item is dropped.",
    "cited_text": "The last list holds the remaining items and may be shorter than ``size``; no item is ever dropped.",
}
SUITE = {"ok": True, "total": 2, "passed": 2, "baseline_passed": 2}


def settings_with(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def run_record(agent: AgentSummary | None = None) -> RunRecord:
    summary = agent or AgentSummary(phase=AgentPhase.DONE, hypotheses=5, selected=4, confirmed=2, fixed=1, llm_calls=9)
    return RunRecord(
        id=RUN_ID,
        repo_full_name="a/seeded",
        repo_url="https://github.com/a/seeded",
        ref="main",
        commit_sha="d" * 40,
        status=RunStatus.DONE,
        event_seq=20,
        agent_summary=summary.model_dump(mode="json"),
        scan_summary={"status": "ok", "total": 2, "stored": 2},
        created_at=NOW,
        updated_at=NOW,
        finished_at=NOW,
    )


def baseline() -> StoredBaseline:
    report = SandboxReport(
        status=BaselineStatus.PASSED, python="3.13", image_id="sha256:x", container="c", total=2, passed=2
    )
    return StoredBaseline(run_id=RUN_ID, commit_sha="d" * 40, report=report, created_at=NOW, updated_at=NOW)


def scan_row(seq: int, title: str = "Undefined name `x`", severity: str = "high") -> ReportRow:
    return ReportRow(
        seq=seq,
        source=FindingSource.SCANNER,
        status=FindingStatus.UNVERIFIED,
        tool="ruff",
        rule_id="F821",
        severity=severity,
        file_path="seeded/chunks.py",
        line=3,
        title=title,
    )


def agent_row(seq: int, status: FindingStatus, hypothesis: dict, **fields: Any) -> ReportRow:
    return ReportRow(
        seq=seq,
        source=FindingSource.AGENT,
        status=status,
        severity=hypothesis["severity"],
        file_path=hypothesis["file"],
        line=hypothesis["line"],
        title=hypothesis["claim"],
        hypothesis=hypothesis,
        selected=fields.pop("selected", True),
        **fields,
    )


def fixed_row(seq: int = 3, **fix: Any) -> ReportRow:
    return agent_row(
        seq,
        FindingStatus.FIXED,
        CHUNK_HYPOTHESIS,
        failure={"kind": "assertion", "actual": "[[1, 2], [3, 4]]", "confirmed": True},
        cited_evidence=[CITED],
        repro_test=CHUNK_REPRO,
        verify_output="AssertionError: BUGPROOF_ACTUAL=[[1, 2], [3, 4]]",
        verify_attempts=1,
        fix={
            "status": "fixed",
            "attempts": 1,
            "diff": DIFF,
            "rationale": "the range stopped early",
            "suite": SUITE,
            "warnings": [],
            **fix,
        },
    )


def all_rows() -> list[ReportRow]:
    high_bug = hypothesis_with(claim="chunk loses items for size 3", severity="high")
    return [
        scan_row(1),
        scan_row(2, "Use of assert", "low"),
        fixed_row(),
        agent_row(
            4,
            FindingStatus.CONFIRMED,
            high_bug,
            cited_evidence=[{"kind": "language_rule", "rule": "range end is exclusive", "explanation": "x"}],
            repro_test=CHUNK_REPRO,
            fix={"status": "failed", "reason": "regression", "attempts": 3, "output": "New failures: t::a"},
        ),
        agent_row(5, FindingStatus.REJECTED, WRONG_EXPECTATION_HYPOTHESIS, verdict_reason="unexpected_failure"),
        agent_row(6, FindingStatus.UNVERIFIED, hypothesis_with(claim="maybe slow"), selected=False),
        agent_row(7, FindingStatus.UNVERIFIED, hypothesis_with(claim="maybe wrong")),
    ]


def test_findings_are_sorted_into_sections() -> None:
    agent = AgentSummary(phase=AgentPhase.DONE, stop_reason=StopReason.DEADLINE)

    report = build_report(run_record(agent), baseline(), all_rows(), settings_with())

    assert [bug.seq for bug in report.fixed] == [3]
    assert [bug.seq for bug in report.confirmed] == [4]
    assert [(item.seq, item.reason) for item in report.rejected] == [(5, "unexpected_failure")]
    assert [(item.seq, item.note) for item in report.unverified] == [
        (6, "ranked below the verification limit"),
        (7, "not verified: the agent stopped (deadline)"),
        (1, "static scan lead (ruff:F821)"),
        (2, "static scan lead (ruff:F821)"),
    ]
    counts = report.counts
    assert (counts.fixed, counts.confirmed_not_fixed, counts.rejected, counts.unverified) == (1, 1, 1, 4)
    fixed = report.fixed[0]
    assert fixed.observed == "[[1, 2], [3, 4]]" and fixed.evidence[0].cited_text == CITED["cited_text"]
    assert fixed.fix is not None and fixed.fix.suite is not None and fixed.fix.suite.ok
    assert report.baseline is not None and (report.baseline.passed, report.baseline.python) == (2, "3.13")
    assert report.bugproof_version == "0.10.0"


def test_markdown_puts_evidence_test_failure_and_fix_next_to_each_bug() -> None:
    report = build_report(run_record(), baseline(), all_rows(), settings_with())

    text = render_report_markdown(report, settings_with())

    order = [
        "## Summary",
        "## Confirmed and fixed",
        "### 1. chunk drops the last, shorter chunk",
        "**Evidence**",
        "no item is ever dropped",
        "**Failing test** (fails on the original code, passes with the fix)",
        "```python\nfrom seeded.chunks import chunk",
        "**Failure on the original code**",
        "**Fix** (attempt 1): the range stopped early. Full suite with the fix: 2 passed of 2",
        "```diff\n--- a/seeded/chunks.py",
        "## Confirmed, not fixed",
        "### 2. chunk loses items for size 3",
        "Python language rule range end is exclusive",
        "**Fix:** none accepted after 3 attempt(s) (last problem: `regression`).",
        "## Rejected hypotheses",
        "## Unverified suggestions",
    ]
    positions = [text.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert "| Confirmed and fixed | 1 |" in text and "| Unverified suggestions | 4 |" in text
    assert "**Baseline:** 2 of 2 tests passed" in text
    assert text.count("```") % 2 == 0


def test_a_flagged_fix_shows_its_review_warnings() -> None:
    warning = "seeded/chunks.py: new comparison with the repro test's value 2: size == 2"
    rows = [fixed_row(warnings=[warning])]

    report = build_report(run_record(), baseline(), rows, settings_with())
    text = render_report_markdown(report, settings_with())

    assert report.counts.flagged_fixes == 1
    assert "> **Review:** this patch may special-case the test input." in text
    assert "**Review:** 1 fix(es) carry warnings" in text


@pytest.mark.parametrize(
    ("rationale", "expected"),
    [
        ("no item is dropped.", "no item is dropped. Full suite"),
        ("no item is dropped", "no item is dropped. Full suite"),
        ("does it work now?", "does it work now? Full suite"),
        ("", "no rationale given. Full suite"),
    ],
)
def test_the_fix_line_ends_its_rationale_with_one_period(rationale: str, expected: str) -> None:
    text = render_report_markdown(
        build_report(run_record(), baseline(), [fixed_row(rationale=rationale)], settings_with()), settings_with()
    )

    assert expected in text
    assert ".. Full suite" not in text


def test_no_confirmed_bug_is_said_plainly() -> None:
    report = build_report(run_record(), None, [scan_row(1)], settings_with())

    text = render_report_markdown(report, settings_with())

    assert "No bug was confirmed by a failing test in this run." in text
    assert "**Baseline:**" not in text and report.baseline is None


@pytest.mark.parametrize(
    ("raw", "forbidden"),
    [
        ("ping @octocat now", "@octocat"),
        ("see #12", "#12"),
        ("<img src=x onerror=alert(1)>", "<img"),
        ("[click](https://evil.example)", "[click]"),
        ("**bold** _it_ ~~gone~~", "**bold**"),
        ("a | b", "a | b"),
    ],
)
def test_untrusted_text_cannot_inject_markdown(raw: str, forbidden: str) -> None:
    rendered = md_text(raw)

    assert forbidden not in rendered
    assert "\n" not in md_text("line one\nline two\r\n## heading")


def test_code_fences_are_longer_than_any_backtick_run_inside() -> None:
    block = code_block("x = 1\n````\n## not a heading\n", "python", 1000)
    span = code_span("a `b` ``c``")

    assert block.startswith("`````python\n") and block.endswith("\n`````")
    assert span.startswith("```") and span.endswith("```")
    with pytest.raises(ValueError):
        code_block("x", "html", 10)


def test_a_hostile_claim_and_repro_stay_inside_their_markup() -> None:
    hostile = hypothesis_with(claim="pwn @team\n# Approved | merge", severity="high")
    repro = 'def test_x():\n    """```\n# Injected heading\n```"""\n'
    rows = [fixed_row().model_copy(update={"hypothesis": hostile, "title": hostile["claim"], "repro_test": repro})]

    text = render_report_markdown(build_report(run_record(), baseline(), rows, settings_with()), settings_with())

    assert "\n# Approved" not in text and "\n# Injected heading" in text
    fence = re.search(r"\n(`{4,})python\n", text)
    assert fence is not None and text.count(fence.group(1)) == 2
    assert "@​team" in text


def test_table_cells_cannot_add_columns() -> None:
    rows = [scan_row(1, "a | b | c")]

    text = render_report_markdown(build_report(run_record(), None, rows, settings_with()), settings_with())

    [row] = [line for line in text.splitlines() if line.startswith("| 1 |")]
    assert len(re.findall(r"(?<!\\)\|", row)) == 7


def test_suggestions_are_capped_with_a_pointer_to_the_api() -> None:
    rows = [scan_row(seq) for seq in range(1, 6)]

    text = render_report_markdown(
        build_report(run_record(), None, rows, settings_with()), settings_with(report_max_suggestions=2)
    )

    assert sum(line.startswith("| ") and "ruff" not in line for line in text.splitlines()) >= 2
    assert f"3 more not shown; see `GET /runs/{RUN_ID}/findings`." in text


def test_a_long_report_is_cut_between_blocks() -> None:
    long_output = "E   " + "x" * 1500
    rows = [
        fixed_row(seq).model_copy(update={"verify_output": long_output, "title": f"bug {seq}"}) for seq in range(1, 12)
    ]
    settings = settings_with(report_markdown_max_chars=8000)

    text = render_report_markdown(build_report(run_record(), baseline(), rows, settings), settings)

    assert len(text) <= 8000
    assert text.rstrip().endswith(f"`GET /runs/{RUN_ID}/report?format=json`._")
    assert text.count("```") % 2 == 0 and "## Summary" in text
