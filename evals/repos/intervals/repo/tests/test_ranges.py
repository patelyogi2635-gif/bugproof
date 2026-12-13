from intervals.ranges import length, overlaps


def test_nested_intervals_overlap() -> None:
    assert overlaps(1, 5, 2, 3)


def test_separate_intervals_do_not_overlap() -> None:
    assert not overlaps(1, 2, 4, 5)


def test_length() -> None:
    assert length(1, 3) == 3


def test_empty_length() -> None:
    assert length(5, 1) == 0
