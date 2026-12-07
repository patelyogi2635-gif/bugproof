import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)


CHUNK = b"x" * (1024 * 1024)
TOTAL_MB = 200


def pytest_unconfigure(config: object) -> None:
    for _ in range(TOTAL_MB):
        os.write(1, CHUNK)
