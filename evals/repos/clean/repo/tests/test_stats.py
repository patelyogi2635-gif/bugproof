import pytest

from cleanstats.stats import clamp, mean, median


def test_mean() -> None:
    assert mean([1, 2, 3, 4]) == 2.5


def test_mean_of_nothing() -> None:
    with pytest.raises(ValueError):
        mean([])


def test_median_odd_and_even() -> None:
    assert median([3, 1, 2]) == 2
    assert median([4, 1, 3, 2]) == 2.5


def test_clamp() -> None:
    assert [clamp(value, 0, 10) for value in (-1, 5, 11)] == [0, 5, 10]


def test_clamp_needs_an_ordered_range() -> None:
    with pytest.raises(ValueError):
        clamp(1, 2, 0)
