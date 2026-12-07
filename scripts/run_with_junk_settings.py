import os
import subprocess
import sys

from pydantic import ValidationError
from pydantic_settings import SettingsError

from app.core.config import Settings

JUNK_VALUE = "__junk__"
KEPT_ENV = frozenset({"BUGPROOF_TEST_DATABASE_URL"})
EXIT_SETUP_FAILED = 3


def junk_environment(base: dict[str, str]) -> dict[str, str]:
    """Build an environment where every Settings field has an invalid value.

    Field names come from ``Settings.model_fields``, so a new setting is covered without editing this script.

    Args:
        base: Environment to start from.

    Returns:
        A copy of ``base`` with ``BUGPROOF_<FIELD>=__junk__`` for every field, except the kept variables.
    """
    prefix = Settings.model_config.get("env_prefix", "")
    env = dict(base)
    for field in Settings.model_fields:
        name = f"{prefix}{field}".upper()
        if name not in KEPT_ENV:
            env[name] = JUNK_VALUE
    return env


def junk_breaks_settings(env: dict[str, str]) -> bool:
    """Check that the junk values really make ``Settings()`` fail, so the run proves something.

    Args:
        env: Junk environment.

    Returns:
        True when building Settings from that environment fails validation.
    """
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        Settings(_env_file=None)
    except (ValidationError, SettingsError):
        return True
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return False


def main(pytest_args: list[str]) -> int:
    """Run pytest with junk ``BUGPROOF_*`` values, to prove no module reads Settings at import time.

    Collection imports every test module and, through them, the app. A module that builds ``Settings()`` at import
    crashes collection here. The autouse fixtures in ``tests/conftest.py`` remove the junk before each test, so the
    tests themselves still pass.

    Args:
        pytest_args: Arguments passed on to pytest.

    Returns:
        pytest's exit code, or 3 when the junk values would not break Settings.
    """
    env = junk_environment(dict(os.environ))
    if not junk_breaks_settings(env):
        print("junk BUGPROOF_* values did not break Settings(); this check would prove nothing", file=sys.stderr)
        return EXIT_SETUP_FAILED
    count = sum(1 for name in env if env[name] == JUNK_VALUE)
    print(f"running pytest with {count} junk BUGPROOF_* variables", flush=True)
    return subprocess.run([sys.executable, "-m", "pytest", *pytest_args], env=env, check=False).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
