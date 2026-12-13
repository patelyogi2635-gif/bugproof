import pytest

from textwin.text import initials, word_count
from textwin.windows import sliding_windows


def test_width_larger_than_the_list_gives_no_windows() -> None:
    assert sliding_windows([1, 2], 3) == []


def test_first_window() -> None:
    assert sliding_windows([1, 2, 3, 4], 2)[0] == [1, 2]


def test_width_must_be_positive() -> None:
    with pytest.raises(ValueError):
        sliding_windows([1], 0)


def test_word_count() -> None:
    assert word_count("one two  three") == 3


def test_initials() -> None:
    assert initials("ada lovelace") == "AL"
