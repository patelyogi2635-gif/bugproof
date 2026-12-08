import random

import httpx


def parse_retry_after(response: httpx.Response) -> float | None:
    """Read a Retry-After header given in seconds.

    Args:
        response: HTTP response.

    Returns:
        Seconds to wait, or None when the header is missing or not a non-negative number of seconds.
    """
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def jittered_backoff(attempt: int, base_s: float, max_s: float) -> float:
    """Exponential backoff with jitter, so many clients do not retry at the same moment.

    Args:
        attempt: Zero-based attempt number that just failed.
        base_s: Delay ceiling for the first retry.
        max_s: Largest delay ceiling.

    Returns:
        Seconds to wait, between half and all of ``min(max_s, base_s * 2**attempt)``.
    """
    ceiling = min(max_s, base_s * 2**attempt)
    return ceiling * random.uniform(0.5, 1.0)
