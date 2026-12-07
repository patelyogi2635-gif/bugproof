import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)


def test_allocates_until_killed() -> None:
    hoard = []
    for _ in range(100_000):
        hoard.append(bytearray(10 * 1024 * 1024))
    assert hoard
