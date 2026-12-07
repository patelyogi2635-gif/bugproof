import os

import pytest

if not os.path.exists("/opt/bugproof/SANDBOX"):
    pytest.skip("only runs inside the BugProof sandbox image", allow_module_level=True)


def test_spins_forever() -> None:
    while True:
        pass


def test_still_runs() -> None:
    assert True
