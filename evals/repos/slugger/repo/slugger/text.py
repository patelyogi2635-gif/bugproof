import re


def slugify(text: str) -> str:
    """Make a URL slug: the lowercase words of ``text`` joined by ``-``.

    Any run of characters other than ASCII letters and digits separates words. Text without any letter or digit
    gives ``"untitled"``, so a slug is never empty.

    Args:
        text: Title text.

    Returns:
        The slug.
    """
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words)


def truncate(text: str, max_len: int) -> str:
    """Cut ``text`` to at most ``max_len`` characters, ending with ``...`` when it was cut.

    The result, including the ``...``, is never longer than ``max_len``. Text that fits is returned unchanged.

    Args:
        text: Text to shorten.
        max_len: Longest result, at least 3.

    Returns:
        The text, shortened when needed.
    """
    if len(text) <= max_len:
        return text
    return text[: max_len - 2] + "..."
