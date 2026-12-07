import asyncio
import hashlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.process import ProcessResult
from app.sandbox.controller import (
    REPO_DIR,
    build_exec_args,
    build_repo_tar,
    clean_message,
    container_labels,
    container_name,
    create_and_copy,
    docker,
    remove_container,
    remove_container_blocking,
)
from app.sandbox.model import SandboxInfo
from app.scanners.model import (
    BanditItem,
    ParsedOutput,
    RuffItem,
    ScanFinding,
    ScanReport,
    ScanStatus,
    ScanTool,
    Severity,
    ToolRun,
    ToolStatus,
)

logger = logging.getLogger(__name__)

SCAN_KIND = "scan"
SCAN_TAR_NAME = "scan-input.tar"
SCANNERS_DIR = "/opt/scanners"
SCANNER_PYTHON = f"{SCANNERS_DIR}/bin/python"
RUFF_BIN = f"{SCANNERS_DIR}/bin/ruff"
BANDIT_INI = f"{SCANNERS_DIR}/bandit.ini"
PYTHON_SUFFIX = ".py"
REPO_PREFIX = f"{REPO_DIR}/"
CURRENT_DIR_PREFIX = "./"
TIMEOUT_EXIT_CODES = frozenset({124, 137, -9})
MAX_PATH_CHARS = 500
MAX_RAW_PATH_CHARS = 2000
MAX_LINE = 2**31 - 1
FINGERPRINT_CHARS = 32
FIELD_SEPARATOR = "\x1f"
RULE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
PATH_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")
SYNTAX_ERROR_RULE = "invalid-syntax"
RUFF_HIGH_CODES = frozenset({"F821", "F822", "F823", "F631", "F632", "F704", "F706", "F707"})
RUFF_HIGH_PREFIXES = ("E9", "PLE")
RUFF_MEDIUM_PREFIXES = ("F", "B", "PLW", "ASYNC", "RUF")
BANDIT_SEVERITIES = {"HIGH": Severity.HIGH, "MEDIUM": Severity.MEDIUM, "LOW": Severity.LOW}
BANDIT_CONFIDENCES = frozenset({"high", "medium", "low"})
SEVERITY_RANK = {Severity.HIGH: 0, Severity.MEDIUM: 1, Severity.LOW: 2}
TOOLS = (ScanTool.RUFF, ScanTool.BANDIT)


def is_python_source(relative: str) -> bool:
    """Tell whether a repository file goes into the scan container.

    Args:
        relative: POSIX path relative to the repository root.

    Returns:
        True for ``.py`` files.
    """
    return relative.endswith(PYTHON_SUFFIX)


def with_kill_timeout(argv: list[str], settings: Settings) -> list[str]:
    """Wrap a scanner command in ``timeout -s KILL`` inside the container.

    The kill happens in the container, so one slow tool ends without taking the container (and the other tool)
    with it.

    Args:
        argv: Scanner command.
        settings: Application settings (``scan_tool_timeout_s``).

    Returns:
        The wrapped command.
    """
    return ["timeout", "-s", "KILL", f"{settings.scan_tool_timeout_s:g}", *argv]


def ruff_argv(settings: Settings) -> list[str]:
    """Build the ruff command: our rules only, the repository's config files ignored (``--isolated``).

    Args:
        settings: Application settings (``scan_ruff_*``).

    Returns:
        The command inside the container, run from ``/work/repo``.
    """
    argv = [
        RUFF_BIN,
        "check",
        "--isolated",
        "--no-cache",
        "--exit-zero",
        "--output-format",
        "json",
        "--target-version",
        settings.scan_ruff_target_version,
        "--select",
        ",".join(settings.scan_ruff_select),
    ]
    if settings.scan_ruff_ignore:
        argv += ["--ignore", ",".join(settings.scan_ruff_ignore)]
    return with_kill_timeout([*argv, "."], settings)


def bandit_argv(settings: Settings) -> list[str]:
    """Build the bandit command.

    ``python -I`` keeps the working directory (the repository) off ``sys.path``, so a ``bandit.py`` or ``json.py``
    in the repository cannot replace the real module. ``--ini`` points at our own file: without it bandit reads the
    repository's ``.bandit``, which can exclude everything.

    Args:
        settings: Application settings (``scan_bandit_*``).

    Returns:
        The command inside the container, run from ``/work/repo``.
    """
    argv = [
        SCANNER_PYTHON,
        "-I",
        "-m",
        "bandit",
        "--recursive",
        "--format",
        "json",
        "--quiet",
        "--ini",
        BANDIT_INI,
        "--confidence-level",
        settings.scan_bandit_min_confidence,
        "--exit-zero",
    ]
    if settings.scan_bandit_skip:
        argv += ["--skip", ",".join(settings.scan_bandit_skip)]
    return with_kill_timeout([*argv, "."], settings)


def normalize_path(raw: str) -> str | None:
    """Turn a path a scanner reported into a safe repository-relative POSIX path.

    Args:
        raw: Path from the scanner output: absolute under ``/work/repo``, or relative (``./a.py`` or ``a.py``).

    Returns:
        The relative path, or None when it points outside the repository, has empty, ``.`` or ``..`` parts,
        control characters or backslashes, or is longer than 500 characters.
    """
    if len(raw) > MAX_RAW_PATH_CHARS or PATH_CONTROL_CHARS.search(raw):
        return None
    if raw.startswith(REPO_PREFIX):
        relative = raw[len(REPO_PREFIX) :]
    elif raw.startswith("/"):
        return None
    else:
        relative = raw.removeprefix(CURRENT_DIR_PREFIX)
    if not relative or len(relative) > MAX_PATH_CHARS:
        return None
    if any(part in ("", ".", "..") for part in relative.split("/")):
        return None
    return relative


def normalize_line(value: int | None) -> int | None:
    """Keep a reported line number only when it is a plausible 1-based line.

    Args:
        value: Reported line.

    Returns:
        The line, or None.
    """
    if value is None or not 1 <= value <= MAX_LINE:
        return None
    return value


def ruff_severity(code: str) -> Severity:
    """Rank a ruff rule: crashes waiting to happen first.

    Args:
        code: Rule code such as ``F821``, or ``invalid-syntax``.

    Returns:
        HIGH for syntax errors, undefined names and always-true asserts; MEDIUM for the other bug-focused
        families; LOW otherwise.
    """
    if not code[:1].isupper() or code in RUFF_HIGH_CODES or code.startswith(RUFF_HIGH_PREFIXES):
        return Severity.HIGH
    if code.startswith(RUFF_MEDIUM_PREFIXES):
        return Severity.MEDIUM
    return Severity.LOW


def bandit_severity(value: str) -> Severity:
    """Map bandit's severity; anything unknown (such as ``UNDEFINED``) counts as LOW.

    Args:
        value: ``issue_severity`` from bandit.

    Returns:
        The severity.
    """
    return BANDIT_SEVERITIES.get(value.upper(), Severity.LOW)


def fingerprint(tool: ScanTool, rule_id: str, file_path: str, line: int | None) -> str:
    """Identify a finding within a run, so the same report from a retried write is stored once.

    Args:
        tool: Scanner.
        rule_id: Rule.
        file_path: Repository-relative path.
        line: Line, or None.

    Returns:
        32 hex characters of a SHA-256 hash.
    """
    raw = FIELD_SEPARATOR.join([tool.value, rule_id, file_path, str(line or 0)])
    return hashlib.sha256(raw.encode()).hexdigest()[:FINGERPRINT_CHARS]


def build_finding(
    tool: ScanTool,
    rule_id: str | None,
    severity: Severity,
    raw_path: str,
    raw_line: int | None,
    message: str,
    details: dict[str, Any],
    settings: Settings,
) -> ScanFinding | None:
    """Validate and clean one finding.

    Args:
        tool: Scanner.
        rule_id: Rule as reported.
        severity: Normalized severity.
        raw_path: Path as reported.
        raw_line: Line as reported.
        message: Message as reported (it can quote repository code).
        details: Small extra fields, already validated.
        settings: Application settings (``scan_max_message_chars``).

    Returns:
        The finding, or None when the rule or the path is unusable.
    """
    path = normalize_path(raw_path)
    if rule_id is None or RULE_ID.fullmatch(rule_id) is None or path is None:
        return None
    line = normalize_line(raw_line)
    return ScanFinding(
        tool=tool,
        rule_id=rule_id,
        severity=severity,
        file_path=path,
        line=line,
        title=clean_message(message, settings.scan_max_message_chars) or rule_id,
        fingerprint=fingerprint(tool, rule_id, path, line),
        details=details,
    )


def load_json(data: bytes) -> Any:
    """Parse scanner output.

    Args:
        data: Raw output, already size-checked.

    Returns:
        The parsed value.

    Raises:
        ValueError: When the output is not valid UTF-8 JSON or nests too deeply to parse.
    """
    try:
        return json.loads(data)
    except RecursionError as exc:
        raise ValueError("scanner output nests too deeply") from exc


def validate_items(items: list[Any], model: type[BaseModel]) -> tuple[list[Any], int]:
    """Validate each entry on its own, so one malformed entry does not discard the rest.

    Args:
        items: Raw entries.
        model: Pydantic model of one entry.

    Returns:
        The valid entries and the number rejected.
    """
    valid: list[Any] = []
    dropped = 0
    for item in items:
        try:
            valid.append(model.model_validate(item))
        except ValidationError:
            dropped += 1
    return valid, dropped


def parse_ruff(data: bytes, settings: Settings) -> ParsedOutput:
    """Parse ``ruff check --output-format json`` output.

    Args:
        data: Raw output, already size-checked.
        settings: Application settings.

    Returns:
        Valid findings and the number of rejected entries.

    Raises:
        ValueError: When the output is not JSON or not a list.
    """
    parsed = load_json(data)
    if not isinstance(parsed, list):
        raise ValueError("ruff output is not a list")
    items, dropped = validate_items(parsed, RuffItem)
    findings: list[ScanFinding] = []
    for item in items:
        code = item.code or SYNTAX_ERROR_RULE
        location = item.location
        details: dict[str, Any] = {}
        if location is not None and location.column is not None and 1 <= location.column <= MAX_LINE:
            details["column"] = location.column
        if item.name is not None and RULE_ID.fullmatch(item.name):
            details["rule_name"] = item.name
        finding = build_finding(
            ScanTool.RUFF,
            code,
            ruff_severity(code),
            item.filename,
            location.row if location else None,
            item.message,
            details,
            settings,
        )
        if finding is None:
            dropped += 1
        else:
            findings.append(finding)
    return ParsedOutput(findings=findings, dropped=dropped)


def parse_bandit(data: bytes, settings: Settings) -> ParsedOutput:
    """Parse ``bandit --format json`` output. Only ``results`` is read; ``metrics`` and the ``code`` snippets are
    ignored, so no repository source is stored.

    Args:
        data: Raw output, already size-checked.
        settings: Application settings.

    Returns:
        Valid findings and the number of rejected entries.

    Raises:
        ValueError: When the output is not JSON or has no ``results`` list.
    """
    parsed = load_json(data)
    results = parsed.get("results") if isinstance(parsed, dict) else None
    if not isinstance(results, list):
        raise ValueError("bandit output has no results list")
    items, dropped = validate_items(results, BanditItem)
    findings: list[ScanFinding] = []
    for item in items:
        details: dict[str, Any] = {}
        confidence = (item.issue_confidence or "").lower()
        if confidence in BANDIT_CONFIDENCES:
            details["confidence"] = confidence
        if item.issue_cwe is not None and item.issue_cwe.id is not None and 0 < item.issue_cwe.id < 100_000:
            details["cwe"] = item.issue_cwe.id
        if item.test_name is not None and RULE_ID.fullmatch(item.test_name):
            details["rule_name"] = item.test_name
        finding = build_finding(
            ScanTool.BANDIT,
            item.test_id,
            bandit_severity(item.issue_severity),
            item.filename,
            item.line_number,
            item.issue_text,
            details,
            settings,
        )
        if finding is None:
            dropped += 1
        else:
            findings.append(finding)
    return ParsedOutput(findings=findings, dropped=dropped)


PARSERS: dict[ScanTool, Callable[[bytes, Settings], ParsedOutput]] = {
    ScanTool.RUFF: parse_ruff,
    ScanTool.BANDIT: parse_bandit,
}


def read_tool_result(tool: ScanTool, result: ProcessResult, settings: Settings) -> tuple[ToolRun, list[ScanFinding]]:
    """Turn one scanner process result into a status and its findings.

    Our own observations (timeout, size, exit code) come before parsing.

    Args:
        tool: Scanner.
        result: Captured process result; stdout was read with ``head_bytes = scan_max_output_bytes + 1``.
        settings: Application settings.

    Returns:
        The tool's run record and its findings (empty unless the status is OK).
    """
    base = {"tool": tool, "exit_code": None if result.timed_out else result.exit_code, "duration_s": result.duration_s}
    if result.timed_out or result.exit_code in TIMEOUT_EXIT_CODES:
        return ToolRun(**base, status=ToolStatus.TIMEOUT), []
    if result.stdout.total_bytes > settings.scan_max_output_bytes:
        return ToolRun(**base, status=ToolStatus.OUTPUT_TOO_LARGE), []
    if result.exit_code != 0:
        return ToolRun(**base, status=ToolStatus.FAILED), []
    try:
        parsed = PARSERS[tool](result.stdout.head, settings)
    except ValueError:
        return ToolRun(**base, status=ToolStatus.INVALID_OUTPUT), []
    run = ToolRun(**base, status=ToolStatus.OK, found=len(parsed.findings), dropped=parsed.dropped)
    return run, parsed.findings


def finding_order(finding: ScanFinding) -> tuple[int, str, int, str, str]:
    """Sort key: most severe first, then by place in the repository.

    Args:
        finding: Finding.

    Returns:
        ``(severity rank, path, line, tool, rule)``.
    """
    return (SEVERITY_RANK[finding.severity], finding.file_path, finding.line or 0, finding.tool.value, finding.rule_id)


def dedupe_and_cap(findings: list[ScanFinding], max_findings: int) -> tuple[list[ScanFinding], int, Counter]:
    """Drop repeated findings, order them and keep the most severe ones.

    Args:
        findings: Findings of every tool.
        max_findings: Most findings to keep.

    Returns:
        The kept findings in storage order, the number of distinct findings and their count per severity.
    """
    unique: dict[str, ScanFinding] = {}
    for finding in findings:
        unique.setdefault(finding.fingerprint, finding)
    ordered = sorted(unique.values(), key=finding_order)
    return ordered[:max_findings], len(ordered), Counter(finding.severity for finding in ordered)


def overall_status(runs: list[ToolRun]) -> ScanStatus:
    """Summarize the tools' statuses.

    Args:
        runs: One record per tool.

    Returns:
        OK when every tool worked, FAILED when none did, PARTIAL otherwise.
    """
    ok = sum(run.status == ToolStatus.OK for run in runs)
    if ok == len(runs):
        return ScanStatus.OK
    return ScanStatus.FAILED if ok == 0 else ScanStatus.PARTIAL


def build_scan_report(
    image_id: str, files: int, results: list[tuple[ToolRun, list[ScanFinding]]], settings: Settings
) -> ScanReport:
    """Combine the tools' results into one report.

    Args:
        image_id: Sandbox image the scan ran in.
        files: Python files scanned.
        results: Each tool's run record and findings.
        settings: Application settings (``scan_max_findings``).

    Returns:
        The report; counts describe every distinct finding, the list holds at most ``scan_max_findings``.
    """
    runs = [run for run, _ in results]
    kept, total, by_severity = dedupe_and_cap(
        [finding for _, findings in results for finding in findings], settings.scan_max_findings
    )
    return ScanReport(
        status=overall_status(runs),
        image_id=image_id,
        files=files,
        tools=runs,
        total=total,
        stored=len(kept),
        truncated=total > len(kept),
        by_severity={severity: by_severity.get(severity, 0) for severity in Severity},
        findings=kept,
    )


def skipped_report(image_id: str, reason: str) -> ScanReport:
    """Report a scan that did not run because of the repository itself.

    Args:
        image_id: Sandbox image.
        reason: ``too_many_files``, ``repo_too_large`` or ``no_python_files``.

    Returns:
        A SKIPPED report.
    """
    return ScanReport(status=ScanStatus.SKIPPED, reason=reason, image_id=image_id)


async def run_tool(name: str, tool: ScanTool, settings: Settings) -> tuple[ToolRun, list[ScanFinding]]:
    """Run one scanner in the scan container and read its JSON output, never more than the cap.

    Args:
        name: Container name.
        tool: Scanner.
        settings: Application settings.

    Returns:
        The tool's run record and findings.
    """
    argv = ruff_argv(settings) if tool == ScanTool.RUFF else bandit_argv(settings)
    result = await docker(
        build_exec_args(name, argv, settings, workdir=REPO_DIR),
        settings,
        timeout_s=settings.scan_tool_timeout_s + settings.sandbox_control_timeout_s,
        on_timeout=partial(remove_container_blocking, name, settings),
        head_bytes=settings.scan_max_output_bytes + 1,
        tail_bytes=0,
    )
    run, findings = read_tool_result(tool, result, settings)
    logger.info(
        "scan_tool_finished",
        extra={"tool": tool.value, "status": run.status.value, "found": run.found, "dropped": run.dropped},
    )
    return run, findings


async def run_scan(
    repo_dir: Path, work_dir: Path, run_id: UUID, attempt: str, info: SandboxInfo, settings: Settings
) -> ScanReport:
    """Scan the repository's Python files with ruff and bandit in a fresh container that never has a network.

    The container gets only the ``.py`` files, installs nothing and runs no repository code. It is always removed,
    also when this task is cancelled or a step fails.

    Args:
        repo_dir: Checked-out repository.
        work_dir: Host folder for the tar file.
        run_id: Run the container belongs to.
        attempt: Attempt token (lowercase hex).
        info: Result of ``check_sandbox_ready``.
        settings: Application settings.

    Returns:
        The scan report.

    Raises:
        AppError: SANDBOX_UNAVAILABLE when docker cannot be used; SANDBOX_FAILED when a container step breaks.
    """
    tar_path = work_dir / SCAN_TAR_NAME
    try:
        files = await asyncio.to_thread(build_repo_tar, repo_dir, tar_path, settings, is_python_source)
    except AppError as exc:
        if exc.code != ErrorCode.REPO_LIMIT_EXCEEDED:
            raise
        logger.info("scan_skipped", extra={"reason": exc.details.get("reason")})
        return skipped_report(info.image_id, str(exc.details.get("reason")))
    if files == 0:
        return skipped_report(info.image_id, "no_python_files")
    name = container_name(run_id, attempt, SCAN_KIND)
    labels = container_labels(run_id, attempt, int(time.time()))
    logger.info("scan_started", extra={"container": name, "files": files})
    try:
        await create_and_copy(name, labels, info.image_id, False, tar_path, settings)
        results = [await run_tool(name, tool, settings) for tool in TOOLS]
    finally:
        removed = await remove_container(name, settings)
        logger.info("scan_container_removed", extra={"container": name, "removed": removed})
    report = build_scan_report(info.image_id, files, results, settings)
    logger.info("scan_finished", extra={"status": report.status.value, "total": report.total})
    return report


def scan_summary_event(report: ScanReport) -> dict[str, Any]:
    """Small event payload describing a scan.

    Args:
        report: Scan report.

    Returns:
        Status, per-tool status and counts; never messages or paths.
    """
    return {
        "status": report.status.value,
        "reason": report.reason,
        "tools": {run.tool.value: run.status.value for run in report.tools},
        "total": report.total,
        "stored": report.stored,
        "by_severity": {severity.value: count for severity, count in report.by_severity.items()},
    }
