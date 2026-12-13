from slugger.text import slugify


def test_holdout_text_without_words() -> None:
    assert slugify("") == "untitled"
    assert slugify("?! --") == "untitled"
