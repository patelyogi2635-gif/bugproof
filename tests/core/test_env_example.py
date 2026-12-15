from pathlib import Path

from app.core.config import Settings

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
PREFIX = "BUGPROOF_"
COMMENTED = "# " + PREFIX
NOT_SETTINGS = {"BUGPROOF_PG_PORT"}
REQUIRED = {
    "BUGPROOF_DATABASE_URL",
    "BUGPROOF_GITHUB_TOKEN",
    "BUGPROOF_GROQ_API_KEY",
    "BUGPROOF_OPENROUTER_API_KEY",
    "BUGPROOF_AUTH_GITHUB_CLIENT_ID",
    "BUGPROOF_AUTH_GITHUB_CLIENT_SECRET",
    "BUGPROOF_AUTH_ADMIN_GITHUB_LOGINS",
}
NOT_LISTED = {"BUGPROOF_APP_VERSION"}


def optional_lines() -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.startswith(COMMENTED):
            name, _, value = line[2:].partition("=")
            entries[name] = value
    return entries


def required_lines() -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.startswith(PREFIX):
            name, _, value = line.partition("=")
            entries[name] = value
    return entries


def test_every_setting_is_listed_once() -> None:
    fields = {f"{PREFIX}{name.upper()}" for name in Settings.model_fields}
    listed = set(optional_lines()) | set(required_lines())

    assert required_lines().keys() == REQUIRED
    assert listed - NOT_SETTINGS == fields - NOT_LISTED


def test_uncommented_defaults_equal_the_code_defaults(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    lines = [f"{name}={value}" for name, value in optional_lines().items() if value and name not in NOT_SETTINGS]
    env_file.write_text("\n".join([*lines, "BUGPROOF_LOG_LEVEL=WARNING"]) + "\n", encoding="utf-8")

    from_file = Settings(_env_file=env_file)

    assert from_file.log_level == "WARNING"
    assert from_file == Settings(_env_file=None).model_copy(update={"log_level": "WARNING"})
