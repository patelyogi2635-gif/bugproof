import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings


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
