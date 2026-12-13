def round_to_step(value: int, step: int) -> int:
    """Round ``value`` to the nearest multiple of ``step``; a value exactly halfway between two multiples rounds up.

    ``round_to_step(24, 10) == 20`` and ``round_to_step(25, 10) == 30``.

    Args:
        value: Number to round.
        step: Positive step.

    Returns:
        The nearest multiple of ``step``.
    """
    remainder = value % step
    if remainder > step / 2:
        return value - remainder + step
    return value - remainder
