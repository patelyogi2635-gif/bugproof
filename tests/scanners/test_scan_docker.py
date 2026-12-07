from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.sandbox.model import SandboxInfo
from app.scanners.controller import run_scan
from app.scanners.model import ScanStatus, ScanTool, Severity, ToolStatus
from tests.sandbox.docker_helpers import containers_of, small_settings

PLANTED = Path(__file__).parent / "fixtures" / "planted"
PLANTED_FINDINGS = {
    ("ruff", "B006", "app_code.py", 4),
    ("ruff", "F821", "app_code.py", 10),
    ("ruff", "F631", "app_code.py", 14),
    ("bandit", "B602", "app_code.py", 18),
    ("bandit", "B506", "app_code.py", 24),
    ("bandit", "B307", "app_code.py", 28),
}
ATTEMPT = "0123456789abcdef"


@pytest.fixture
def settings(sandbox_info: SandboxInfo, tmp_path: Path) -> Settings:
    return small_settings(tmp_path / "workspaces")


@pytest.mark.timeout(120)
async def test_planted_repo_gives_exactly_the_expected_findings(
    settings: Settings, sandbox_info: SandboxInfo, tmp_path: Path
) -> None:
    run_id = uuid4()

    report = await run_scan(PLANTED, tmp_path, run_id, ATTEMPT, sandbox_info, settings)

    assert report.status == ScanStatus.OK, report.tools
    assert [(run.tool, run.status, run.dropped) for run in report.tools] == [
        (ScanTool.RUFF, ToolStatus.OK, 0),
        (ScanTool.BANDIT, ToolStatus.OK, 0),
    ]
    assert {(f.tool.value, f.rule_id, f.file_path, f.line) for f in report.findings} == PLANTED_FINDINGS
    assert report.by_severity == {Severity.HIGH: 3, Severity.MEDIUM: 3, Severity.LOW: 0}
    assert report.files == 3 and report.image_id == sandbox_info.image_id
    assert await containers_of(run_id, settings) == []


@pytest.mark.timeout(60)
async def test_repo_without_python_files_is_skipped_without_a_container(
    settings: Settings, sandbox_info: SandboxInfo, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# docs only\n", encoding="utf-8")

    report = await run_scan(repo, tmp_path, uuid4(), ATTEMPT, sandbox_info, settings)

    assert (report.status, report.reason, report.tools) == (ScanStatus.SKIPPED, "no_python_files", [])


@pytest.mark.timeout(120)
async def test_tool_timeout_kills_only_the_tool(settings: Settings, sandbox_info: SandboxInfo, tmp_path: Path) -> None:
    run_id = uuid4()
    hasty = settings.model_copy(update={"scan_tool_timeout_s": 0.001})

    report = await run_scan(PLANTED, tmp_path, run_id, ATTEMPT, sandbox_info, hasty)

    assert [run.status for run in report.tools] == [ToolStatus.TIMEOUT, ToolStatus.TIMEOUT]
    assert (report.status, report.findings) == (ScanStatus.FAILED, [])
    assert await containers_of(run_id, settings) == []


@pytest.mark.timeout(120)
async def test_output_over_the_cap_is_not_parsed(settings: Settings, sandbox_info: SandboxInfo, tmp_path: Path) -> None:
    capped = settings.model_copy(update={"scan_max_output_bytes": 1024})

    report = await run_scan(PLANTED, tmp_path, uuid4(), ATTEMPT, sandbox_info, capped)

    assert [run.status for run in report.tools] == [ToolStatus.OUTPUT_TOO_LARGE, ToolStatus.OUTPUT_TOO_LARGE]
    assert report.findings == []
