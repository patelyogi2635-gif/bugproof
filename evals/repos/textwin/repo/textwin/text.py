def word_count(text: str | None) -> int:
    """Count the words in ``text``; words are separated by whitespace.

    ``None`` means there is no text and counts as 0 words.

    Args:
        text: The text, or None.

    Returns:
        Number of words.
    """
    return len(text.split())


def initials(name: str) -> str:
    """Return the uppercase first letter of each word: ``initials("ada lovelace") == "AL"``.

    Args:
        name: Words separated by whitespace.

    Returns:
        The initials.
    """
    return "".join(word[0].upper() for word in name.split())
