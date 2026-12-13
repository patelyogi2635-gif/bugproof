from slugger.text import truncate


def test_holdout_result_fits_max_len() -> None:
    assert truncate("abcdefghij", 6) == "abc..."
    assert len(truncate("x" * 50, 10)) == 10
