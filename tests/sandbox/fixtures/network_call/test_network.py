import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)

import socket


def test_direct_tcp_is_blocked() -> None:
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 443), timeout=3)


def test_dns_is_blocked() -> None:
    with pytest.raises(OSError):
        socket.getaddrinfo("pypi.org", 443)


def test_host_gateway_is_blocked() -> None:
    with pytest.raises(OSError):
        socket.create_connection(("host.docker.internal", 5432), timeout=3)


def test_only_loopback_exists() -> None:
    assert [name for _, name in socket.if_nameindex()] == ["lo"]
