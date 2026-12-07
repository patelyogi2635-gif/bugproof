from app_code import add_item, total


def test_add_item():
    assert add_item(1, []) == [1]


def test_broken_total():
    assert total([1, 2]) == 3
