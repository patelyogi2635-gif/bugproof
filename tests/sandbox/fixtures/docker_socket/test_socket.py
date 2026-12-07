import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)

import socket


@pytest.mark.parametrize("path", ["/var/run/docker.sock", "/run/docker.sock"])
def test_socket_file_is_absent(path: str) -> None:
    assert not os.path.exists(path)


@pytest.mark.parametrize("port", [2375, 2376])
def test_docker_tcp_api_is_unreachable(port: int) -> None:
    with pytest.raises(OSError):
        socket.create_connection(("172.17.0.1", port), timeout=3)
