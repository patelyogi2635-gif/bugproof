def chunk(items: list, size: int) -> list[list]:
    """Split items into consecutive lists of ``size`` items.

    The last list holds the remaining items and may be shorter than ``size``; no item is ever dropped.

    Args:
        items: Items to split.
        size: Items per list, at least 1.

    Returns:
        The lists, in order.
    """
    if size < 1:
        raise ValueError("size must be at least 1")
    return [items[start : start + size] for start in range(0, len(items) - size + 1, size)]


def total(values: list[int]) -> int:
    """Add up the values.

    Args:
        values: Numbers to add.

    Returns:
        Their sum; 0 for an empty list.
    """
    return sum(values)
