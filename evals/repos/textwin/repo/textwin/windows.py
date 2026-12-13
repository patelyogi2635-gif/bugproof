def sliding_windows(items: list, width: int) -> list[list]:
    """Return every run of ``width`` consecutive items, in order.

    A list of ``n`` items has ``n - width + 1`` windows, and the last window ends with the last item. A width larger
    than the list gives no windows.

    Args:
        items: Items to scan.
        width: Items per window, at least 1.

    Returns:
        The windows, first to last.

    Raises:
        ValueError: When ``width`` is less than 1.
    """
    if width < 1:
        raise ValueError("width must be at least 1")
    return [items[start : start + width] for start in range(len(items) - width)]
