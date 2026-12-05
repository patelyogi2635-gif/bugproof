import re

_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(text: str, separator: str = "-") -> str:
    cleaned = _SLUG.sub(separator, text.lower())
    return cleaned.strip(separator)


def want_bytes(value: str | bytes, encoding: str = "utf-8") -> bytes:
    if isinstance(value, str):
        return value.encode(encoding)
    return value


def chunks(items: list[int], size: int) -> list[list[int]]:
    return [items[i : i + size] for i in range(0, len(items), size) if size > 0]
