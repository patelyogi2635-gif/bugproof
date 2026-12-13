def mean(values: list[float]) -> float:
    """Return the arithmetic mean of ``values``.

    Args:
        values: Numbers.

    Returns:
        Their mean.

    Raises:
        ValueError: When ``values`` is empty.
    """
    if not values:
        raise ValueError("mean of an empty list")
    return sum(values) / len(values)


def median(values: list[float]) -> float:
    """Return the middle value of ``values``; for an even count, the mean of the two middle values.

    Args:
        values: Numbers, in any order.

    Returns:
        The median.

    Raises:
        ValueError: When ``values`` is empty.
    """
    if not values:
        raise ValueError("median of an empty list")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def clamp(value: float, low: float, high: float) -> float:
    """Limit ``value`` to the closed range ``[low, high]``.

    Args:
        value: Number to limit.
        low: Smallest allowed value.
        high: Largest allowed value.

    Returns:
        ``low`` when value is below it, ``high`` when above it, else ``value``.

    Raises:
        ValueError: When ``low`` is greater than ``high``.
    """
    if low > high:
        raise ValueError("low must not be greater than high")
    return min(max(value, low), high)
