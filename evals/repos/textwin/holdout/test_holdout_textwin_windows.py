from textwin.windows import sliding_windows


def test_holdout_the_last_window_is_kept() -> None:
    assert sliding_windows(["a", "b", "c"], 3) == [["a", "b", "c"]]
    assert sliding_windows([5, 6, 7, 8], 3)[-1] == [6, 7, 8]
