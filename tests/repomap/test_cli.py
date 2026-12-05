from pathlib import Path

import pytest

from app.repomap.__main__ import main

FIXTURE = Path(__file__).parent / "fixtures" / "sample_repo"
GOLDEN_DIR = Path(__file__).parent / "golden"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)


def test_cli_prints_rendered_map(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(FIXTURE)]) == 0

    captured = capsys.readouterr()
    assert captured.out == (GOLDEN_DIR / "sample_repo.txt").read_text(encoding="utf-8")
    assert "estimated tokens:" in captured.err


def test_cli_budget_option(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(FIXTURE), "--budget", "150"]) == 0

    assert capsys.readouterr().out == (GOLDEN_DIR / "sample_repo.small.txt").read_text(encoding="utf-8")


def test_cli_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(FIXTURE), "--json"]) == 0

    assert capsys.readouterr().out == (GOLDEN_DIR / "sample_repo.json").read_text(encoding="utf-8")


def test_cli_missing_folder(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main([str(tmp_path / "nope")]) == 1

    assert capsys.readouterr().err == "error: Repository folder not found\n"


def test_cli_negative_budget(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(FIXTURE), "--budget", "-1"]) == 2
