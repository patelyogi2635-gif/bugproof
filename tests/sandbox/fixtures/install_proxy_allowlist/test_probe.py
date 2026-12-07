import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)

import json

PROBE_FILE = "/work/home/probe.json"


def load_probe() -> dict[str, str]:
    with open(PROBE_FILE) as handle:
        return json.load(handle)


def test_install_ran_and_left_a_probe() -> None:
    assert os.path.exists(PROBE_FILE)


def test_direct_egress_was_blocked_during_install() -> None:
    probe = load_probe()
    assert probe["direct_tcp"].startswith("blocked")
    assert probe["direct_dns"].startswith("blocked")


def test_proxy_refused_a_host_outside_the_allowlist() -> None:
    assert "403" in load_probe()["proxy_example"]


def test_package_is_installed() -> None:
    import probe_pkg

    assert probe_pkg.VALUE == 1
