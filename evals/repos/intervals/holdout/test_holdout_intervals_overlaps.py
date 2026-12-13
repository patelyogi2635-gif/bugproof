from intervals.ranges import overlaps


def test_holdout_touching_and_single_point_intervals() -> None:
    assert overlaps(10, 20, 0, 10)
    assert overlaps(0, 0, 0, 0)
