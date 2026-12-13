from textwin.text import word_count


def test_holdout_none_and_blank_text() -> None:
    assert [word_count(text) for text in (None, "", "   word   ")] == [0, 0, 1]
