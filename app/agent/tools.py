import stat
from pathlib import Path, PurePosixPath

from app.agent.model import ToolAction
from app.core.config import Settings
from app.core.errors import AppError
from app.repomap.controller import render_repo_map
from app.repomap.model import RepoMap
from app.repos.controller import normalize_repo_path, resolve_inside_repo
from app.sandbox.model import SandboxReport, TestOutcome
from app.scanners.model import ScanFinding

READABLE_SUFFIXES = frozenset({".py", ".pyi", ".cfg", ".toml", ".ini", ".txt", ".md", ".rst"})
MIN_QUERY_CHARS = 2
MAX_LINE_CHARS = 200
TRUNCATED_NOTE = "\n[truncated]"
TOOL_ERROR_PREFIX = "error: "


def tool_error(message: str) -> str:
    """Format a tool failure as text for the model; tools never raise to the agent loop.

    Args:
        message: What went wrong.

    Returns:
        ``error: <message>``.
    """
    return f"{TOOL_ERROR_PREFIX}{message}"


def is_tool_error(text: str) -> bool:
    """Tell whether a tool output is an error text.

    Args:
        text: Tool output.

    Returns:
        True for ``tool_error`` output.
    """
    return text.startswith(TOOL_ERROR_PREFIX)


def cap_text(text: str, max_chars: int) -> str:
    """Cut text to a character limit and say so.

    Args:
        text: Any text.
        max_chars: Longest result.

    Returns:
        The text, or its start plus a truncation note.
    """
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - len(TRUNCATED_NOTE))] + TRUNCATED_NOTE


def read_repo_text(repo_dir: Path, path: str, settings: Settings) -> list[str] | str:
    """Read a text file of the checkout for a tool, refusing anything outside it or unsuitable (blocking).

    Args:
        repo_dir: Checked-out repository.
        path: Repository-relative path from the model.
        settings: Application settings (``repomap_max_file_bytes``).

    Returns:
        The file's lines, or an error text.
    """
    normalized = normalize_repo_path(path)
    if normalized is None:
        return tool_error("path not allowed")
    try:
        target = resolve_inside_repo(repo_dir, normalized)
    except AppError:
        return tool_error("path not allowed")
    if PurePosixPath(normalized).suffix.lower() not in READABLE_SUFFIXES:
        return tool_error("only source and text files can be read")
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode):
            return tool_error("not a regular file")
        if info.st_size > settings.repomap_max_file_bytes:
            return tool_error("file too large")
        data = target.read_bytes()
    except OSError:
        return tool_error("file not found")
    if b"\x00" in data:
        return tool_error("binary file")
    return data.decode("utf-8", errors="replace").splitlines()


def numbered(lines: list[str], start: int) -> str:
    """Prefix lines with their 1-based numbers, as the model must cite them.

    Args:
        lines: Lines to show.
        start: Number of the first line.

    Returns:
        ``<number>| <line>`` per line.
    """
    return "\n".join(f"{number:>5}| {line}" for number, line in enumerate(lines, start=start))


def read_file(repo_dir: Path, path: str, start: int | None, end: int | None, settings: Settings) -> str:
    """Tool: show a line range of a repository file with line numbers.

    Args:
        repo_dir: Checked-out repository.
        path: Repository-relative path.
        start: First line (1 when None).
        end: Last line; at most ``agent_read_max_lines`` lines are shown.
        settings: Application settings.

    Returns:
        Numbered lines with a header, or an error text.
    """
    lines = read_repo_text(repo_dir, path, settings)
    if isinstance(lines, str):
        return lines
    if not lines:
        return f"{path}: empty file"
    first = min(max(start or 1, 1), len(lines))
    last = min(end or first + settings.agent_read_max_lines - 1, first + settings.agent_read_max_lines - 1, len(lines))
    last = max(last, first)
    body = numbered(lines[first - 1 : last], first)
    return cap_text(f"{path} lines {first}-{last} of {len(lines)}:\n{body}", settings.agent_tool_result_max_chars)


def search_code(repo_dir: Path, repo_map: RepoMap, query: str, settings: Settings) -> str:
    """Tool: find a literal text in the repository's Python files (no regex, so no catastrophic patterns).

    Args:
        repo_dir: Checked-out repository.
        repo_map: Map whose parsed files are searched.
        query: Literal text, at least two characters.
        settings: Application settings (``agent_search_max_hits``).

    Returns:
        ``path:line: text`` per hit, or a note that nothing matched.
    """
    if len(query.strip()) < MIN_QUERY_CHARS:
        return tool_error("query too short")
    hits: list[str] = []
    for outline in repo_map.files:
        lines = read_repo_text(repo_dir, outline.path, settings)
        if isinstance(lines, str):
            continue
        for number, line in enumerate(lines, start=1):
            if query in line:
                hits.append(f"{outline.path}:{number}: {line.strip()[:MAX_LINE_CHARS]}")
                if len(hits) >= settings.agent_search_max_hits:
                    break
        if len(hits) >= settings.agent_search_max_hits:
            hits.append(f"[stopped at {settings.agent_search_max_hits} hits]")
            break
    if not hits:
        return f"no match for {query!r}"
    return cap_text("\n".join(hits), settings.agent_tool_result_max_chars)


def findings_text(findings: list[ScanFinding], limit: int) -> str:
    """Tool: list scan leads compactly, most severe first (they are unverified).

    Args:
        findings: Scan findings, already ordered.
        limit: Most findings to show.

    Returns:
        One line per finding, numbered by its seq.
    """
    if not findings:
        return "no scan findings"
    lines = [
        f"#{seq} {finding.severity.value} {finding.tool.value}:{finding.rule_id} "
        f"{finding.file_path}:{finding.line or '?'} {finding.title[:MAX_LINE_CHARS]}"
        for seq, finding in enumerate(findings[:limit], start=1)
    ]
    if len(findings) > limit:
        lines.append(f"[{len(findings) - limit} more not shown]")
    return "\n".join(lines)


def baseline_text(report: SandboxReport, limit: int) -> str:
    """Tool: summarize the repository's own test run.

    Args:
        report: Baseline report.
        limit: Most failing tests to list.

    Returns:
        Status, counts and failing test IDs with their messages.
    """
    head = (
        f"status={report.status.value} total={report.total} passed={report.passed} failed={report.failed} "
        f"errors={report.errors} skipped={report.skipped}"
    )
    failing = [case for case in report.tests if case.outcome in (TestOutcome.FAILED, TestOutcome.ERROR)][:limit]
    lines = [f"{case.outcome.value} {case.nodeid}: {(case.message or '')[:MAX_LINE_CHARS]}" for case in failing]
    return "\n".join([head, *lines])


def run_tool(
    action: ToolAction,
    path: str | None,
    start: int | None,
    end: int | None,
    query: str | None,
    repo_dir: Path,
    repo_map: RepoMap,
    findings: list[ScanFinding],
    baseline: SandboxReport,
    settings: Settings,
) -> str:
    """Run one whitelisted, read-only tool (blocking). There is no shell, git, network, docker or write tool.

    Args:
        action: Tool the model asked for.
        path: File path for ``read_file``.
        start: First line for ``read_file``.
        end: Last line for ``read_file``.
        query: Text for ``search_code``.
        repo_dir: Checked-out repository.
        repo_map: Repository map.
        findings: Scan findings.
        baseline: Baseline report.
        settings: Application settings.

    Returns:
        The tool's text output, capped; errors come back as text too.
    """
    if action == ToolAction.READ_FILE and path:
        return read_file(repo_dir, path, start, end, settings)
    if action == ToolAction.SEARCH_CODE and query:
        return search_code(repo_dir, repo_map, query, settings)
    if action == ToolAction.GET_REPO_MAP:
        rendered = render_repo_map(repo_map, settings.agent_hunt_map_tokens, settings).text
        return cap_text(rendered, settings.agent_tool_result_max_chars)
    if action == ToolAction.GET_FINDINGS:
        return cap_text(findings_text(findings, settings.agent_hunt_max_findings), settings.agent_tool_result_max_chars)
    if action == ToolAction.GET_BASELINE:
        text = baseline_text(baseline, settings.agent_hunt_max_failing_tests)
        return cap_text(text, settings.agent_tool_result_max_chars)
    return tool_error(f"unknown tool {action.value}")
