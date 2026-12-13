import os
from functools import cache
from pathlib import Path

import pytest

from app.agent.model import ToolAction
from app.agent.tools import baseline_text, findings_text, read_file, run_tool, search_code
from app.core.config import Settings
from app.repomap.model import RepoMap
from tests.agent.fakes import SEEDED, agent_settings, passing_baseline, seeded_map
from tests.scanners.fakes import finding


@cache
def local_settings() -> Settings:
    return agent_settings(agent_read_max_lines=10, agent_search_max_hits=2)


@cache
def local_map() -> RepoMap:
    return seeded_map(local_settings())


def test_read_file_numbers_lines_and_caps_the_range() -> None:
    text = read_file(SEEDED, "seeded/chunks.py", 13, 100, local_settings())

    assert text.startswith("seeded/chunks.py lines 13-22 of 27:")
    assert "   15|     return [items[start : start + size]" in text
    assert "   23|" not in text


@pytest.mark.parametrize("path", ["seeded\\chunks.py", "./seeded/chunks.py", ".\\seeded\\chunks.py"])
def test_read_file_normalizes_the_path_the_same_on_every_os(path: str) -> None:
    assert read_file(SEEDED, path, 13, 15, local_settings()) == read_file(
        SEEDED, "seeded/chunks.py", 13, 15, local_settings()
    ).replace("seeded/chunks.py", path, 1)


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("../fakes.py", "path not allowed"),
        ("..\\fakes.py", "path not allowed"),
        ("/etc/passwd", "path not allowed"),
        ("C:\\x", "path not allowed"),
        ("seeded//chunks.py", "path not allowed"),
        (".git/config", "path not allowed"),
        ("seeded/missing.py", "file not found"),
        ("seeded/__pycache__", "only source and text files can be read"),
    ],
)
def test_read_file_refuses_unsafe_or_missing_paths(path: str, error: str) -> None:
    assert read_file(SEEDED, path, None, None, local_settings()) == f"error: {error}"


def test_read_file_refuses_binary_and_huge_files(tmp_path: Path) -> None:
    (tmp_path / "bin.txt").write_bytes(b"abc\x00def")
    (tmp_path / "big.py").write_text("x = 1\n" * 100_000)

    assert read_file(tmp_path, "bin.txt", None, None, local_settings()) == "error: binary file"
    assert read_file(tmp_path, "big.py", None, None, local_settings()) == "error: file too large"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
def test_read_file_refuses_symlinks_out_of_the_repo(tmp_path: Path) -> None:
    (tmp_path / "escape.py").symlink_to(Path(__file__))

    assert read_file(tmp_path, "escape.py", None, None, local_settings()) == "error: path not allowed"


def test_search_is_literal_and_capped() -> None:
    assert search_code(SEEDED, local_map(), "def ", local_settings()).count("\n") == 2
    assert "seeded/chunks.py:15:" in search_code(SEEDED, local_map(), "range(0", local_settings())
    assert search_code(SEEDED, local_map(), ".*", local_settings()) == "no match for '.*'"
    assert search_code(SEEDED, local_map(), "x", local_settings()) == "error: query too short"


def test_findings_and_baseline_text() -> None:
    leads = [finding(line=3), finding(line=4)]

    assert findings_text(leads, 1).splitlines()[1] == "[1 more not shown]"
    assert findings_text([], 5) == "no scan findings"
    assert baseline_text(passing_baseline(), 5).startswith("status=passed total=2 passed=2")


def test_run_tool_has_no_write_or_shell_tools() -> None:
    assert {action.value for action in ToolAction} == {
        "read_file",
        "search_code",
        "get_repo_map",
        "get_findings",
        "get_baseline",
        "final",
    }
    result = run_tool(
        ToolAction.FINAL, None, None, None, None, SEEDED, local_map(), [], passing_baseline(), local_settings()
    )
    assert result == "error: unknown tool final"
    rendered = run_tool(
        ToolAction.GET_REPO_MAP, None, None, None, None, SEEDED, local_map(), [], passing_baseline(), local_settings()
    )
    assert "seeded/chunks.py" in rendered
