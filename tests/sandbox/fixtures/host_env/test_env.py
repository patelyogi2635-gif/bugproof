import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)


SENTINEL_VALUE = "bugproof-host-sentinel-7f3a"


def test_no_bugproof_variables() -> None:
    assert not [name for name in os.environ if name.upper().startswith("BUGPROOF_")]


def test_no_host_sentinel_anywhere() -> None:
    assert "SANDBOX_HOST_SENTINEL" not in os.environ
    assert not [name for name, value in os.environ.items() if SENTINEL_VALUE in value]


def test_home_is_inside_the_sandbox() -> None:
    assert os.environ["HOME"] == "/work/home"


def test_no_docker_host_variable() -> None:
    assert "DOCKER_HOST" not in os.environ
