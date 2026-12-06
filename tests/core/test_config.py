import os
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from tests.conftest import is_stray_env, stray_env_names


def test_defaults_load_without_env_file() -> None:
    settings = Settings(_env_file=None)

    assert settings.github_token is None
    assert settings.log_level == "INFO"
    assert settings.workspace_root.is_absolute()


def test_empty_env_value_means_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGPROOF_GITHUB_TOKEN", "")

    assert Settings(_env_file=None).github_token is None


def test_env_values_use_the_prefix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUGPROOF_MAX_FILES", "10")
    monkeypatch.setenv("BUGPROOF_LOG_LEVEL", "debug")
    monkeypatch.setenv("BUGPROOF_WORKSPACE_ROOT", str(tmp_path))

    settings = Settings(_env_file=None)

    assert settings.max_files == 10
    assert settings.log_level == "DEBUG"
    assert settings.workspace_root == tmp_path.resolve()


def test_token_is_hidden_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGPROOF_GITHUB_TOKEN", "ghp_not_a_real_token")

    settings = Settings(_env_file=None)

    assert "ghp_not_a_real_token" not in repr(settings)
    assert settings.github_token is not None
    assert settings.github_token.get_secret_value() == "ghp_not_a_real_token"


@pytest.mark.parametrize(
    ("field", "value"),
    [("http_timeout_s", 0), ("max_files", -1), ("log_level", "LOUD"), ("request_id_max_length", 4)],
)
def test_invalid_values_fail_fast(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


def test_app_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text(encoding="utf-8"))

    assert Settings.model_fields["app_version"].default == pyproject["project"]["version"]


@pytest.mark.parametrize(
    ("name", "stray"),
    [
        ("BUGPROOF_RUN_DEDUPE_WINDOW_S", True),
        ("bugproof_log_level", True),
        ("BUGPROOF_TEST_DATABASE_URL", False),
        ("HTTPS_PROXY", True),
        ("http_proxy", True),
        ("ALL_PROXY", True),
        ("NO_PROXY", False),
        ("PATH", False),
        ("MY_BUGPROOF_X", False),
    ],
)
def test_is_stray_env(name: str, stray: bool) -> None:
    assert is_stray_env(name) is stray


def test_tests_start_without_stray_variables() -> None:
    assert stray_env_names(os.environ) == []
    assert Settings.model_config["env_file"] is None


def test_settings_ignore_a_dotenv_in_the_working_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("BUGPROOF_RUN_DEDUPE_WINDOW_S=0\nBUGPROOF_LOG_LEVEL=ERROR\n")
    monkeypatch.chdir(tmp_path)

    settings = Settings()

    assert settings.run_dedupe_window_s == Settings.model_fields["run_dedupe_window_s"].default
    assert settings.log_level == "INFO"
