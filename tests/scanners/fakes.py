from pathlib import Path

from app.core.config import Settings
from app.runs.model import RunRecord
from app.scanners.controller import fingerprint
from app.scanners.model import ScanFinding, ScanReport, ScanStatus, ScanTool, Severity, ToolRun, ToolStatus


def finding(
    rule_id: str = "B006",
    severity: Severity = Severity.MEDIUM,
    file_path: str = "pkg/a.py",
    line: int | None = 3,
    tool: ScanTool = ScanTool.RUFF,
) -> ScanFinding:
    """Build a valid finding for tests.

    Args:
        rule_id: Rule.
        severity: Severity.
        file_path: Repository-relative path.
        line: Line.
        tool: Scanner.

    Returns:
        The finding.
    """
    return ScanFinding(
        tool=tool,
        rule_id=rule_id,
        severity=severity,
        file_path=file_path,
        line=line,
        title=f"{rule_id} message",
        fingerprint=fingerprint(tool, rule_id, file_path, line),
    )


def scan_report_of(findings: list[ScanFinding], status: ScanStatus = ScanStatus.OK) -> ScanReport:
    """Build a scan report with exact counts for the given findings.

    Args:
        findings: Findings in storage order.
        status: Overall status.

    Returns:
        The report.
    """
    return ScanReport(
        status=status,
        image_id="sha256:fake",
        files=1,
        tools=[ToolRun(tool=tool, status=ToolStatus.OK) for tool in ScanTool],
        total=len(findings),
        stored=len(findings),
        by_severity={severity: sum(f.severity == severity for f in findings) for severity in Severity},
        findings=findings,
    )


async def empty_scan(run: RunRecord, workspace: Path, settings: Settings) -> ScanReport:
    """Fake scan step that finds nothing."""
    return scan_report_of([])
