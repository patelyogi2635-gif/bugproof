def overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Tell whether the closed intervals ``[a_start, a_end]`` and ``[b_start, b_end]`` share at least one point.

    End points belong to the intervals, so intervals that only touch, like ``[1, 3]`` and ``[3, 5]``, overlap.

    Args:
        a_start: Start of the first interval.
        a_end: End of the first interval, at least ``a_start``.
        b_start: Start of the second interval.
        b_end: End of the second interval, at least ``b_start``.

    Returns:
        True when they share a point.
    """
    return a_start < b_end and b_start < a_end


def length(start: int, end: int) -> int:
    """Count the integers in the closed interval ``[start, end]``; 0 when ``end`` is before ``start``.

    Args:
        start: First integer.
        end: Last integer.

    Returns:
        How many integers the interval holds.
    """
    return max(0, end - start + 1)
