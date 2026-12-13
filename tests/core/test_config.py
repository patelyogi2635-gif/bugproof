import os
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, agent_hard_limit_s, pipeline_budget_s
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


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"agent_max_verify": 9, "agent_max_hypotheses": 8}, "agent_max_verify"),
        ({"agent_hunt_map_tokens": 3000, "llm_max_prompt_tokens": 6000}, "agent_hunt_map_tokens"),
        ({"session_exec_timeout_s": 300.0, "sandbox_test_timeout_s": 300.0}, "session_exec_timeout_s"),
        ({"llm_groq_small_model": "openai/gpt-oss-120b"}, "llm_groq_small_model must differ"),
        ({"llm_groq_small_tpm": 1000}, "llm_groq_small_tpm"),
        ({"llm_openrouter_tiers": []}, "llm_openrouter_tiers"),
        ({"llm_openrouter_tiers": ["small", "small"]}, "llm_openrouter_tiers"),
        ({"agent_hunt_map_tokens": 2000, "agent_hunt_source_tokens": 3000}, "agent_hunt_source_tokens"),
    ],
)
def test_agent_and_routing_limits_are_checked(overrides: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **overrides)


def test_agent_time_is_part_of_the_job_budget() -> None:
    enabled = Settings(_env_file=None)
    disabled = Settings(_env_file=None, agent_enabled=False)

    assert pipeline_budget_s(enabled) - pipeline_budget_s(disabled) == agent_hard_limit_s(enabled)
    assert pipeline_budget_s(enabled) < enabled.run_job_timeout_s
    assert agent_hard_limit_s(enabled) < enabled.sandbox_container_max_age_s


def test_fix_time_is_part_of_the_agent_limit() -> None:
    fixing = Settings(_env_file=None)
    verifying = Settings(_env_file=None, agent_fix_enabled=False)

    assert agent_hard_limit_s(verifying) == 720 + 90 + 60 + 4 * 30
    assert agent_hard_limit_s(fixing) - agent_hard_limit_s(verifying) == 600 + 90 + 240 + 4 * 30
    assert pipeline_budget_s(fixing) == 3000 < fixing.run_job_timeout_s == 3300 < fixing.sandbox_container_max_age_s


def test_a_long_fix_phase_must_fit_the_job_timeout() -> None:
    with pytest.raises(ValidationError, match="agent_fix_timeout_s"):
        Settings(_env_file=None, agent_fix_timeout_s=1000.0)
    assert Settings(_env_file=None, agent_fix_timeout_s=1000.0, agent_fix_enabled=False).agent_fix_timeout_s == 1000.0


def test_default_fix_limits() -> None:
    settings = Settings(_env_file=None)

    assert (settings.agent_fix_attempts, settings.agent_fix_max_edits, settings.agent_fix_max_files) == (3, 5, 2)
    assert (settings.agent_fix_timeout_s, settings.agent_fix_max_diff_lines, settings.app_version) == (
        600.0,
        80,
        "0.10.0",
    )


def test_default_agent_limits() -> None:
    settings = Settings(_env_file=None)

    assert settings.llm_groq_small_model == "openai/gpt-oss-20b"
    assert (settings.agent_max_hypotheses, settings.agent_max_verify, settings.agent_max_llm_calls) == (8, 5, 40)


def test_agent_limits_are_ignored_while_the_agent_is_off() -> None:
    settings = Settings(_env_file=None, agent_enabled=False, agent_max_verify=9, agent_max_hypotheses=8)

    assert settings.agent_max_verify == 9
