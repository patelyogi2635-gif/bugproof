from money.percent import discount_percent


def test_holdout_other_prices() -> None:
    assert discount_percent(80, 60) == 25.0
    assert discount_percent(10, 10) == 0.0
