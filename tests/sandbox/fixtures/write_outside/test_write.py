import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)

import errno

CHUNK = b"x" * (1024 * 1024)


@pytest.mark.parametrize("target", ["/etc/planted", "/usr/lib/planted", "/opt/bugproof/planted", "/planted"])
def test_root_filesystem_is_read_only(target: str) -> None:
    with pytest.raises(OSError) as caught, open(target, "w") as handle:
        handle.write("x")
    assert caught.value.errno in (errno.EROFS, errno.EACCES)


def test_tmp_is_size_limited() -> None:
    with pytest.raises(OSError) as caught, open("/tmp/fill", "wb") as handle:
        for _ in range(10_000):
            handle.write(CHUNK)
            handle.flush()
    os.remove("/tmp/fill")
    assert caught.value.errno == errno.ENOSPC


def test_repo_copy_is_writable() -> None:
    with open("scratch.txt", "w") as handle:
        handle.write("ok")
