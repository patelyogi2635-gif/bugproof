from pkg.utils import chunks, slugify


def test_slugify():
    assert slugify("Hello World") == "hello-world"


def test_chunks():
    assert chunks([1, 2, 3], 2) == [[1, 2], [3]]
