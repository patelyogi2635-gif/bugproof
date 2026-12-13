def merge_settings(base: dict, override: dict | None = None, keep_none: bool = True) -> dict:
    """Return a new dict with ``base`` updated by ``override``; neither input is changed.

    By default a ``None`` value in ``override`` is skipped, so it never erases a value from ``base``. Pass
    ``keep_none=True`` to copy ``None`` values as well.

    Args:
        base: Default settings.
        override: Settings that win over ``base``; None means no override.
        keep_none: Whether a ``None`` value in ``override`` replaces the base value.

    Returns:
        The merged settings.
    """
    result = dict(base)
    for key, value in (override or {}).items():
        if value is None and not keep_none:
            continue
        result[key] = value
    return result


def parse_bool(text: str) -> bool:
    """Read ``true``, ``yes``, ``1`` or ``on`` (any case, surrounding spaces ignored) as True, anything else as False.

    Args:
        text: Setting text.

    Returns:
        The flag.
    """
    return text.strip().lower() in {"true", "yes", "1", "on"}
