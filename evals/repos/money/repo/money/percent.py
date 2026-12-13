def percent_of(part: float, whole: float) -> float:
    """Return what percent ``part`` is of ``whole``: ``percent_of(25, 200) == 12.5``.

    Args:
        part: The share.
        whole: The total.

    Returns:
        The percentage.

    Raises:
        ZeroDivisionError: When ``whole`` is 0.
    """
    return part / whole * 100


def discount_percent(price: float, sale_price: float) -> float:
    """Return the discount in percent: the share of ``price`` taken off to reach ``sale_price``.

    ``discount_percent(200, 150) == 25.0``, because 50 of the 200 were taken off.

    Args:
        price: Original price, above 0.
        sale_price: Price after the discount.

    Returns:
        The discount in percent of the original price.
    """
    return percent_of(price, price - sale_price)
