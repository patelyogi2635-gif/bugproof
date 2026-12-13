from slugger.text import slugify, truncate


def test_slugify_words() -> None:
    assert slugify("Hello, World!") == "hello-world"


def test_slugify_spaces() -> None:
    assert slugify("a  b") == "a-b"


def test_short_text_is_unchanged() -> None:
    assert truncate("hello", 10) == "hello"


def test_long_text_ends_with_dots() -> None:
    assert truncate("hello world", 8).endswith("...")
