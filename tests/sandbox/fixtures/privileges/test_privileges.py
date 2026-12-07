import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)


def status_field(name: str) -> str:
    with open("/proc/self/status") as handle:
        for line in handle:
            if line.startswith(name + ":"):
                return line.split(":", 1)[1].strip()
    raise AssertionError(name)


def test_runs_as_the_sandbox_user() -> None:
    assert os.getuid() == 10001
    assert os.geteuid() != 0


def test_no_capabilities() -> None:
    assert int(status_field("CapEff"), 16) == 0
    assert int(status_field("CapBnd"), 16) == 0


def test_no_new_privileges() -> None:
    assert status_field("NoNewPrivs") == "1"


def test_seccomp_filter_is_active() -> None:
    assert status_field("Seccomp") == "2"
