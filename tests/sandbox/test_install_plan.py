from pathlib import Path

from app.core.config import Settings
from app.sandbox.controller import find_requirement_files, plan_install

VENV = ["uv", "venv", "--quiet", "--system-site-packages", "--python", "3.13", "/work/venv"]
INSTALL_PREFIX = ["uv", "pip", "install", "--python", "/work/venv/bin/python"]


def touch(root: Path, *paths: str) -> None:
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("")


def test_repo_without_dependencies_installs_nothing(settings: Settings, tmp_path: Path) -> None:
    touch(tmp_path, "test_a.py")

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.venv_argv == VENV
    assert plan.install_argv is None
    assert not plan.needs_network


def test_root_requirement_files(settings: Settings, tmp_path: Path) -> None:
    touch(
        tmp_path,
        "requirements.txt",
        "requirements-dev.txt",
        "test-requirements.txt",
        "docs-requirements.txt",
        "notes.txt",
    )

    assert find_requirement_files(tmp_path) == ["requirements-dev.txt", "requirements.txt", "test-requirements.txt"]


def test_requirements_folder_prefers_test_files(tmp_path: Path) -> None:
    touch(tmp_path, "requirements/tests.txt", "requirements/docs.txt", "requirements/dev.txt")

    assert find_requirement_files(tmp_path) == ["requirements/tests.txt"]


def test_requirements_folder_falls_back_to_dev(tmp_path: Path) -> None:
    touch(tmp_path, "requirements/dev.txt", "requirements/docs.txt")

    assert find_requirement_files(tmp_path) == ["requirements/dev.txt"]


def test_unsafe_file_names_are_refused(tmp_path: Path) -> None:
    touch(tmp_path, "--index-url=x-requirements.txt", "requirements.txt")

    assert find_requirement_files(tmp_path) == ["requirements.txt"]


def test_project_with_test_extra(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[project.optional-dependencies]\ntest = ["pytest"]\ndocs = ["sphinx"]\n'
    )

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.install_argv == [*INSTALL_PREFIX, "--editable", ".[test]"]
    assert plan.sources == [".[test]"]


def test_setup_py_only(settings: Settings, tmp_path: Path) -> None:
    touch(tmp_path, "setup.py", "requirements.txt")

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.install_argv == [*INSTALL_PREFIX, "-r", "requirements.txt", "--editable", "."]


def test_dependency_groups(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[dependency-groups]\ntests = ["pytest"]\nlint = ["ruff"]\n'
    )

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.install_argv == [*INSTALL_PREFIX, "--editable", ".", "--group", "tests"]


def test_dev_group_is_skipped_when_a_test_group_exists(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[dependency-groups]\ntests = ["pytest"]\ndev = ["tox", "sphinx"]\n'
    )

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.sources == [".", "group:tests"]


def test_dev_extra_and_group_are_the_fallback(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[project.optional-dependencies]\ndev = ["pytest"]\ndocs = ["sphinx"]\n'
        '[dependency-groups]\ndev = ["pytest"]\n'
    )

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.sources == [".[dev]", "group:dev"]


def test_build_system_without_project_table_is_installable(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["poetry-core"]\n')

    plan = plan_install(tmp_path, "3.13", settings)

    assert plan.install_argv == [*INSTALL_PREFIX, "--editable", "."]


def test_tool_only_pyproject_is_not_installed(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")

    assert plan_install(tmp_path, "3.13", settings).install_argv is None


def test_every_argument_is_a_plain_string(settings: Settings, tmp_path: Path) -> None:
    touch(tmp_path, "setup.py", "requirements.txt", "requirements/test.txt")

    plan = plan_install(tmp_path, "3.13", settings)

    assert all(isinstance(part, str) and ";" not in part and "&&" not in part for part in plan.install_argv or [])
