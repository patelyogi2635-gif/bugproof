import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)


def test_fork_until_the_pids_limit() -> None:
    forked = 0
    with pytest.raises(OSError):
        for _ in range(100_000):
            if os.fork() == 0:
                os._exit(0)
            forked += 1
    assert forked < 1000
