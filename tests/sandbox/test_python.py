from pathlib import Path

import pytest

from app.core.config import Settings
from app.sandbox.controller import choose_python, read_python_pin, version_allowed


def write_pyproject(root: Path, requires: str) -> None:
    (root / "pyproject.toml").write_text(f'[project]\nname = "x"\nrequires-python = "{requires}"\n')


def test_default_when_nothing_is_declared(settings: Settings, tmp_path: Path) -> None:
    assert choose_python(tmp_path, settings) == "3.13"


@pytest.mark.parametrize(
    ("requires", "expected"),
    [
        (">=3.8", "3.13"),
        (">=3.12,<3.13", "3.12"),
        ("~=3.12.0", "3.12"),
        (">=3.12.1", "3.13"),
        ("==3.12.*", "3.12"),
        ("!=3.13.*", "3.12"),
        (">=3.14", None),
        ("<3.12", None),
    ],
)
def test_requires_python_is_honoured(settings: Settings, tmp_path: Path, requires: str, expected: str | None) -> None:
    write_pyproject(tmp_path, requires)

    assert choose_python(tmp_path, settings) == expected


@pytest.mark.parametrize(("pin", "expected"), [("3.12\n", "3.12"), ("cpython-3.12.4", "3.12"), ("3.11", "3.13")])
def test_python_version_pin(settings: Settings, tmp_path: Path, pin: str, expected: str) -> None:
    (tmp_path / ".python-version").write_text(pin)

    assert choose_python(tmp_path, settings) == expected


def test_pin_outside_requires_python_is_ignored(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / ".python-version").write_text("3.12")
    write_pyproject(tmp_path, ">=3.13")

    assert choose_python(tmp_path, settings) == "3.13"


@pytest.mark.parametrize("pin", ["pypy3.10", "", "\n\n", "system", "3"])
def test_unusable_pin_reads_as_none(settings: Settings, tmp_path: Path, pin: str) -> None:
    (tmp_path / ".python-version").write_text(pin)

    assert read_python_pin(tmp_path, settings) is None


def test_garbage_specifier_is_ignored(settings: Settings, tmp_path: Path) -> None:
    write_pyproject(tmp_path, "not a specifier")

    assert choose_python(tmp_path, settings) == "3.13"


def test_malformed_pyproject_is_ignored(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project\nrequires-python = <3.13")

    assert choose_python(tmp_path, settings) == "3.13"


def test_oversized_pyproject_is_ignored(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, sandbox_max_config_bytes=1024)
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = "<3.13"\n' + "# pad\n" * 1000)

    assert choose_python(tmp_path, settings) == "3.13"


def test_pyproject_that_is_a_folder_is_ignored(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").mkdir()

    assert choose_python(tmp_path, settings) == "3.13"


@pytest.mark.parametrize(
    ("version", "spec", "expected"),
    [("3.12", None, True), ("3.12", "", True), ("3.12", ">=3.12.5", True), ("3.12", ">=3.13", False)],
)
def test_version_allowed(version: str, spec: str | None, expected: bool) -> None:
    assert version_allowed(version, spec) is expected
