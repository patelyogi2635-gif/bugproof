try:
    import orjson as json_impl
except ImportError:
    import json as json_impl

from ..utils import want_bytes


def dumps(payload: dict) -> str:
    result = json_impl.dumps(payload)
    return result.decode() if isinstance(result, bytes) else result


def loads(data: str | bytes) -> dict:
    return json_impl.loads(want_bytes(data))
