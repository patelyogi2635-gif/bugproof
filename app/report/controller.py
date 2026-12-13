import asyncio
import re
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.model import AgentSummary, BugHypothesis, CitedEvidence, EvidenceKind, FixStatus
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.report.model import (
    ReportBaseline,
    ReportBug,
    ReportCounts,
    ReportFix,
    ReportRejected,
    ReportRow,
    ReportSuggestion,
    RunReport,
)
from app.report.repository import load_report_rows
from app.runs.model import REPORT_STATUSES, FindingSource, FindingStatus, RunRecord
from app.runs.repository import get_run
from app.sandbox.model import StoredBaseline
from app.sandbox.repository import get_baseline
from app.scanners.model import ScanSummary, Severity

SEVERITY_RANK = {Severity.HIGH: 0, Severity.MEDIUM: 1, Severity.LOW: 2}
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
BLOCK_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
WHITESPACE = re.compile(r"\s+")
MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]|~&!])")
BACKTICK_RUN = re.compile(r"`+")
ZERO_WIDTH_SPACE = "​"
TEXT_CHARS = 500
SPAN_CHARS = 300
DIFF_CHARS = 8000
SHA_CHARS = 12
TRUNCATION_RESERVE = 400
CODE_LANGUAGES = frozenset({"python", "diff", "text"})
NOT_SELECTED_NOTE = "ranked below the verification limit"
SCAN_NOTE = "static scan lead"


def flat_text(text: str, max_chars: int) -> str:
    """Put text on one line without control characters, capped.

    Args:
        text: Any text.
        max_chars: Longest result.

    Returns:
        Single-line text.
    """
    flat = WHITESPACE.sub(" ", CONTROL_CHARS.sub(" ", text)).strip()
    return flat if len(flat) <= max_chars else flat[: max_chars - 3] + "..."


def md_text(text: str, max_chars: int = TEXT_CHARS) -> str:
    """Render untrusted text as inline Markdown that cannot add links, HTML, formatting, table cells or mentions.

    Markdown characters are backslash-escaped and ``<``/``>`` become entities.

    Args:
        text: Untrusted text (a claim, an explanation, a file path).
        max_chars: Longest text kept before escaping.

    Returns:
        Escaped single-line Markdown; ``@`` and ``#`` get a zero-width space so GitHub does not notify users or link
        issues.
    """
    escaped = MARKDOWN_SPECIAL.sub(r"\\\1", flat_text(text, max_chars))
    escaped = escaped.replace("<", "&lt;").replace(">", "&gt;")
    return escaped.replace("@", "@" + ZERO_WIDTH_SPACE).replace("#", "#" + ZERO_WIDTH_SPACE)


def code_span(text: str, max_chars: int = SPAN_CHARS) -> str:
    """Render untrusted text as an inline code span whose fence is longer than any backtick run inside.

    Args:
        text: Untrusted text.
        max_chars: Longest text kept.

    Returns:
        The code span (not for table cells: GFM splits cells on ``|`` even inside code).
    """
    flat = flat_text(text, max_chars)
    longest = max((len(run) for run in BACKTICK_RUN.findall(flat)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if flat.startswith("`") or flat.endswith("`") else ""
    return f"{fence}{pad}{flat}{pad}{fence}"


def code_block(text: str, language: str, max_chars: int) -> str:
    """Render untrusted text as a fenced code block that nothing inside can close.

    Args:
        text: Untrusted text (a test, a diff, an output).
        language: One of ``python``, ``diff``, ``text``.
        max_chars: Longest text kept; a longer text keeps its start and says so.

    Returns:
        The fenced block.

    Raises:
        ValueError: For another language (a programming error).
    """
    if language not in CODE_LANGUAGES:
        raise ValueError(f"unknown code language {language}")
    body = BLOCK_CONTROL_CHARS.sub("", text).rstrip()
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n[truncated]"
    longest = max((len(run) for run in BACKTICK_RUN.findall(body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{body}\n{fence}"


def location(file: str, line: int | None) -> str:
    """Format ``file:line``.

    Args:
        file: Repository path.
        line: Line number, if known.

    Returns:
        The location text.
    """
    return f"{file}:{line}" if line else file


def severity_order(bug: ReportBug) -> tuple[int, int]:
    """Sort key: most severe first, then ``seq``.

    Args:
        bug: Confirmed bug.

    Returns:
        Sort key.
    """
    return SEVERITY_RANK[bug.severity], bug.seq


def to_bug(row: ReportRow) -> ReportBug:
    """Build a confirmed bug from its finding row.

    Args:
        row: Agent finding with status confirmed or fixed.

    Returns:
        The bug with its evidence, repro test, failure and fix.
    """
    hypothesis = BugHypothesis.model_validate(row.hypothesis)
    failure = row.failure or {}
    return ReportBug(
        seq=row.seq,
        file=hypothesis.file,
        line=hypothesis.line,
        function=hypothesis.function,
        severity=row.severity,
        claim=hypothesis.claim,
        expected=hypothesis.expected,
        predicted_actual=hypothesis.predicted_actual,
        observed=failure.get("actual"),
        evidence=[CitedEvidence.model_validate(item) for item in row.cited_evidence or []],
        repro_test=row.repro_test or "",
        failure_output=row.verify_output,
        verify_attempts=row.verify_attempts,
        fix=ReportFix.model_validate(row.fix) if row.fix else None,
    )


def unverified_note(row: ReportRow, agent: AgentSummary | None) -> str:
    """Explain why a finding stayed unverified.

    Args:
        row: Unverified finding.
        agent: Agent summary.

    Returns:
        A short note.
    """
    if row.source == FindingSource.SCANNER:
        return f"{SCAN_NOTE} ({row.tool}:{row.rule_id})" if row.tool else SCAN_NOTE
    if not row.selected:
        return NOT_SELECTED_NOTE
    if agent is not None and agent.stop_reason is not None:
        return f"not verified: the agent stopped ({agent.stop_reason.value})"
    return "not verified"


def build_report(
    run: RunRecord, baseline: StoredBaseline | None, rows: list[ReportRow], settings: Settings
) -> RunReport:
    """Sort a finished run's findings into the report sections.

    Only findings a failing test proved are ``fixed`` or ``confirmed``; rejected hypotheses are listed with the
    verifier's reason; everything else (unverified hypotheses and every scan lead) is an unverified suggestion.

    Args:
        run: Finished run.
        baseline: Stored baseline, if any.
        rows: Every finding with its records, in ``seq`` order.
        settings: Application settings (``app_version``).

    Returns:
        The report.
    """
    agent = AgentSummary.model_validate(run.agent_summary) if run.agent_summary else None
    fixed: list[ReportBug] = []
    confirmed: list[ReportBug] = []
    rejected: list[ReportRejected] = []
    agent_unverified: list[ReportSuggestion] = []
    scan_unverified: list[ReportSuggestion] = []
    for row in rows:
        if row.source == FindingSource.AGENT and row.status in (FindingStatus.CONFIRMED, FindingStatus.FIXED):
            (fixed if row.status == FindingStatus.FIXED else confirmed).append(to_bug(row))
        elif row.source == FindingSource.AGENT and row.status == FindingStatus.REJECTED:
            function = (row.hypothesis or {}).get("function")
            rejected.append(
                ReportRejected(
                    seq=row.seq,
                    file=row.file_path,
                    line=row.line,
                    function=function,
                    claim=row.title,
                    reason=row.verdict_reason,
                )
            )
        else:
            suggestion = ReportSuggestion(
                seq=row.seq,
                source=row.source,
                tool=row.tool,
                rule_id=row.rule_id,
                severity=row.severity,
                file=row.file_path,
                line=row.line,
                title=row.title,
                note=unverified_note(row, agent),
            )
            (agent_unverified if row.source == FindingSource.AGENT else scan_unverified).append(suggestion)
    report_baseline = (
        ReportBaseline.model_validate(baseline.report.model_dump(include=set(ReportBaseline.model_fields)))
        if baseline
        else None
    )
    counts = ReportCounts(
        fixed=len(fixed),
        confirmed_not_fixed=len(confirmed),
        rejected=len(rejected),
        unverified=len(agent_unverified) + len(scan_unverified),
        flagged_fixes=sum(1 for bug in fixed if bug.fix and bug.fix.warnings),
    )
    return RunReport(
        run_id=run.id,
        repo_full_name=run.repo_full_name,
        repo_url=run.repo_url,
        commit_sha=run.commit_sha,
        finished_at=run.finished_at,
        bugproof_version=settings.app_version,
        counts=counts,
        baseline=report_baseline,
        agent=agent,
        scan=ScanSummary.model_validate(run.scan_summary) if run.scan_summary else None,
        fixed=sorted(fixed, key=severity_order),
        confirmed=sorted(confirmed, key=severity_order),
        rejected=rejected,
        unverified=agent_unverified + scan_unverified,
    )


def summary_blocks(report: RunReport) -> list[str]:
    """Render the report header and summary.

    Args:
        report: The report.

    Returns:
        Markdown blocks.
    """
    counts = report.counts
    header = (
        f"# BugProof report\n\n**Repository:** {code_span(report.repo_full_name)} at "
        f"{code_span(report.commit_sha[:SHA_CHARS])} · **Run:** {code_span(str(report.run_id))} · "
        f"BugProof {md_text(report.bugproof_version, 20)}\n\n"
        "A bug is listed as confirmed only when a generated test failed on the original code twice, showing the "
        "predicted wrong behavior. A fix is accepted only when that test then passes and every test that passed "
        "before still passes. Everything else is an unverified suggestion."
    )
    table = (
        "## Summary\n\n| Result | Count |\n|---|---|\n"
        f"| Confirmed and fixed | {counts.fixed} |\n"
        f"| Confirmed, not fixed | {counts.confirmed_not_fixed} |\n"
        f"| Rejected hypotheses | {counts.rejected} |\n"
        f"| Unverified suggestions | {counts.unverified} |"
    )
    lines: list[str] = []
    if report.baseline is not None:
        baseline = report.baseline
        python = f", Python {md_text(baseline.python, 10)}" if baseline.python else ""
        lines.append(
            f"**Baseline:** {baseline.passed} of {baseline.total} tests passed, {baseline.failed} failed, "
            f"{baseline.errors} errors, {baseline.skipped} skipped (status {code_span(baseline.status.value)}{python})."
        )
    if report.agent is not None:
        agent = report.agent
        stops = [
            f"verification stopped: {agent.stop_reason.value}" if agent.stop_reason else "",
            f"fixing stopped: {agent.fix_stop_reason.value}" if agent.fix_stop_reason else "",
            f"skipped: {md_text(agent.skipped_reason, 60)}" if agent.skipped_reason else "",
        ]
        extra = "; ".join(stop for stop in stops if stop)
        lines.append(
            f"**Agent:** {agent.hypotheses} hypotheses, {agent.selected} verified, {agent.llm_calls} LLM calls, "
            f"{agent.tokens_used} tokens" + (f"; {extra}." if extra else ".")
        )
    if counts.flagged_fixes:
        lines.append(f"**Review:** {counts.flagged_fixes} fix(es) carry warnings; read them before merging.")
    return [header, table, *(["\n\n".join(lines)] if lines else [])]


def predicted_text(bug: ReportBug) -> str:
    """Show the predicted actual behavior.

    Args:
        bug: Confirmed bug.

    Returns:
        ``returns <value>`` or ``raises <Exception>``.
    """
    return f"{bug.predicted_actual.kind.value} {code_span(bug.predicted_actual.value)}"


def evidence_lines(bug: ReportBug) -> list[str]:
    """Render the cited evidence of a bug.

    Args:
        bug: Confirmed bug.

    Returns:
        One list item per citation.
    """
    items: list[str] = []
    for item in bug.evidence:
        if item.kind == EvidenceKind.LANGUAGE_RULE:
            items.append(f"- Python language rule {md_text(item.rule or '', 100)}: {md_text(item.explanation)}")
            continue
        cited = f": {code_span(item.cited_text)}" if item.cited_text else ""
        where = code_span(location(item.file or "", item.line))
        items.append(f"- {item.kind.value.replace('_', ' ')} at {where}{cited} ({md_text(item.explanation)})")
    return items


def sentence(text: str) -> str:
    """Escape text as Markdown and end it with exactly one closing mark.

    Args:
        text: Untrusted text that may or may not end with ``.``, ``!`` or ``?``.

    Returns:
        Escaped Markdown ending with a period unless the text already ends with closing punctuation.
    """
    trimmed = flat_text(text, TEXT_CHARS)
    escaped = md_text(trimmed)
    return escaped if trimmed.endswith((".", "!", "?")) else f"{escaped}."


def fix_text(bug: ReportBug, settings: Settings, agent: AgentSummary | None) -> str:
    """Render the fix part of a bug: the accepted patch with its checks, or why there is none.

    Args:
        bug: Confirmed bug.
        settings: Application settings.
        agent: Agent summary, to say why no fix was attempted.

    Returns:
        Markdown.
    """
    fix = bug.fix
    if fix is None:
        why = "fixing was off or did not reach this bug"
        if agent is not None and agent.fix_stop_reason is not None:
            why = f"the fixer stopped ({agent.fix_stop_reason.value})"
        return f"**Fix:** not attempted ({why})."
    if fix.status == FixStatus.FAILED:
        reason = fix.reason.value if fix.reason else "failed"
        parts = [f"**Fix:** none accepted after {fix.attempts} attempt(s) (last problem: {code_span(reason)})."]
        if fix.output:
            parts.append(code_block(fix.output, "text", settings.report_output_max_chars))
        return "\n\n".join(parts)
    suite = fix.suite
    checks = (
        f" Full suite with the fix: {suite.passed} passed of {suite.total}, no new failures, all "
        f"{suite.baseline_passed} tests that passed before still pass."
        if suite
        else ""
    )
    parts = [f"**Fix** (attempt {fix.attempts}): {sentence(fix.rationale or 'no rationale given')}{checks}"]
    if fix.warnings:
        warnings = "\n".join(f"> - {md_text(warning)}" for warning in fix.warnings)
        parts.append(f"> **Review:** this patch may special-case the test input.\n{warnings}")
    parts.append(code_block(fix.diff or "", "diff", DIFF_CHARS))
    return "\n\n".join(parts)


def bug_block(index: int, bug: ReportBug, settings: Settings, agent: AgentSummary | None) -> str:
    """Render one confirmed bug with its evidence, failing test, failure and fix next to each other.

    Args:
        index: 1-based number in the report.
        bug: Confirmed bug.
        settings: Application settings.
        agent: Agent summary.

    Returns:
        Markdown block.
    """
    observed = f"\n- **Observed:** {code_span(bug.observed)}" if bug.observed else ""
    passes = ", passes with the fix" if bug.fix and bug.fix.status == FixStatus.FIXED else ""
    parts = [
        f"### {index}. {md_text(bug.claim)}",
        f"{code_span(location(bug.file, bug.line))} in {code_span(bug.function)} · severity {bug.severity.value} · "
        f"finding {bug.seq}",
        f"- **Expected:** {md_text(bug.expected)}\n- **Predicted:** {predicted_text(bug)}{observed}",
        "**Evidence**\n\n" + "\n".join(evidence_lines(bug)),
        f"**Failing test** (fails on the original code{passes})\n\n"
        + code_block(bug.repro_test, "python", settings.agent_repro_max_chars),
    ]
    if bug.failure_output:
        parts.append(
            "**Failure on the original code**\n\n"
            + code_block(bug.failure_output, "text", settings.report_output_max_chars)
        )
    parts.append(fix_text(bug, settings, agent))
    return "\n\n".join(parts)


def table_cell(text: str, max_chars: int = 200) -> str:
    """Render untrusted text for a table cell.

    Args:
        text: Untrusted text.
        max_chars: Longest text kept.

    Returns:
        Escaped text (``|`` is escaped, so it cannot add a cell).
    """
    return md_text(text, max_chars)


def rejected_blocks(report: RunReport) -> list[str]:
    """Render the rejected hypotheses as a table, one block per row.

    Args:
        report: The report.

    Returns:
        Markdown blocks; empty when nothing was rejected.
    """
    if not report.rejected:
        return []
    head = (
        "## Rejected hypotheses\n\nThe verifier's test did not show the predicted behavior.\n\n"
        "| Finding | Location | Claim | Reason |\n|---|---|---|---|"
    )
    rows = [
        f"| {item.seq} | {table_cell(location(item.file, item.line))} | {table_cell(item.claim)} | "
        f"{table_cell(item.reason or '')} |"
        for item in report.rejected
    ]
    return [head, *rows]


def unverified_blocks(report: RunReport, settings: Settings) -> list[str]:
    """Render the unverified suggestions as a table, capped at ``report_max_suggestions`` rows.

    Args:
        report: The report.
        settings: Application settings.

    Returns:
        Markdown blocks; empty when there are none.
    """
    if not report.unverified:
        return []
    head = (
        "## Unverified suggestions\n\nNo failing test proves these; treat them as leads.\n\n"
        "| Finding | Source | Severity | Location | Title | Note |\n|---|---|---|---|---|---|"
    )
    shown = report.unverified[: settings.report_max_suggestions]
    rows = [
        f"| {item.seq} | {item.source.value} | {item.severity.value} | {table_cell(location(item.file, item.line))} | "
        f"{table_cell(item.title)} | {table_cell(item.note, 100)} |"
        for item in shown
    ]
    hidden = len(report.unverified) - len(shown)
    tail = [f"{hidden} more not shown; see `GET /runs/{report.run_id}/findings`."] if hidden > 0 else []
    return [head, *rows, *tail]


def render_report_markdown(report: RunReport, settings: Settings) -> str:
    """Render the report as Markdown, ready to be a pull request body.

    Every value that came from the repository or a model is escaped or fenced. Blocks are added in order of
    importance (summary, fixed, confirmed, rejected, unverified) while they fit ``report_markdown_max_chars``; the
    rest is replaced by a note, so the cut never lands inside a code block or a table row.

    Args:
        report: The report.
        settings: Application settings.

    Returns:
        Markdown text.
    """
    blocks = summary_blocks(report)
    if report.fixed:
        blocks.append("## Confirmed and fixed")
        blocks += [bug_block(index, bug, settings, report.agent) for index, bug in enumerate(report.fixed, start=1)]
    if report.confirmed:
        blocks.append("## Confirmed, not fixed")
        start = len(report.fixed) + 1
        blocks += [
            bug_block(index, bug, settings, report.agent) for index, bug in enumerate(report.confirmed, start=start)
        ]
    if not report.fixed and not report.confirmed:
        blocks.append("## Confirmed bugs\n\nNo bug was confirmed by a failing test in this run.")
    blocks += rejected_blocks(report)
    blocks += unverified_blocks(report, settings)
    limit = settings.report_markdown_max_chars - TRUNCATION_RESERVE
    kept: list[str] = []
    size = 0
    for block in blocks:
        if size + len(block) + 2 > limit:
            kept.append(
                f"_The report was cut to fit {settings.report_markdown_max_chars} characters; the full report is at "
                f"`GET /runs/{report.run_id}/report?format=json`._"
            )
            break
        kept.append(block)
        size += len(block) + 2
    return "\n\n".join(kept) + "\n"


async def get_run_report(engine: AsyncEngine, run_id: UUID, settings: Settings) -> RunReport:
    """Build the report of a finished run from its stored findings, evidence, fixes, baseline and summaries.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        settings: Application settings.

    Returns:
        The report.

    Raises:
        AppError: RUN_NOT_FOUND; REPORT_NOT_READY (409) until the analysis finished (``done``, or any approval or
            publish state); a failed run has no report.
    """
    async with transaction(engine, settings) as conn:
        run = await get_run(conn, run_id)
        if run is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Run not found", {"run_id": str(run_id)})
        if run.status not in REPORT_STATUSES:
            raise AppError(
                ErrorCode.REPORT_NOT_READY,
                "The report is ready when the run is done",
                {"run_id": str(run_id), "status": run.status.value},
            )
        baseline = await get_baseline(conn, run_id)
        rows = await load_report_rows(conn, run_id)
    return await asyncio.to_thread(build_report, run, baseline, rows, settings)
