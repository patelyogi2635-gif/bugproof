def test_passes() -> None:
    assert True


def test_fails() -> None:
    assert 1 == 2, "planted failure"
