from seeded.chunks import chunk, total


def test_even_split() -> None:
    assert chunk([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]


def test_total() -> None:
    assert total([1, 2, 3]) == 6
