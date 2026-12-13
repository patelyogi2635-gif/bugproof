from money.rounding import round_to_step


def test_holdout_other_halfway_values() -> None:
    assert round_to_step(7, 2) == 8
    assert round_to_step(150, 100) == 200
