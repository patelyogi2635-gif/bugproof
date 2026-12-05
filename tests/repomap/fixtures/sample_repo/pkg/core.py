import hashlib
import hmac

import requests

from . import utils
from .formats import json_format
from .utils import want_bytes


class BadSignature(Exception):
    pass


class Signer:
    default_digest = "sha256"

    def __init__(self, secret_key: str | bytes, salt: str = "pkg.Signer", sep: str = ".") -> None:
        self.secret_key = want_bytes(secret_key)
        self.salt = salt
        self.sep = sep

    def get_signature(self, value: bytes) -> bytes:
        key = hashlib.sha256(self.salt.encode() + self.secret_key).digest()
        return hmac.new(key, value, self.default_digest).hexdigest().encode()

    def sign(self, value: str | bytes) -> bytes:
        data = want_bytes(value)
        return data + self.sep.encode() + self.get_signature(data)

    def unsign(self, signed: str | bytes) -> bytes:
        signed = want_bytes(signed)
        sep = self.sep.encode()
        if sep not in signed:
            raise BadSignature("No separator found")
        value, sig = signed.rsplit(sep, 1)
        if hmac.compare_digest(sig, self.get_signature(value)):
            return value
        elif not sig:
            raise BadSignature("Empty signature")
        else:
            raise BadSignature("Signature does not match")

    async def fetch_key(self, url: str, *, timeout: float = 5.0) -> bytes:
        for attempt in range(3):
            try:
                response = requests.get(url, timeout=timeout)
            except requests.Timeout:
                if attempt == 2:
                    raise
                continue
            if response.ok and response.content:
                return response.content
        return b""


def dump_signed(signer: Signer, payload: dict) -> bytes:
    return signer.sign(json_format.dumps(payload) if payload else utils.slugify("empty"))
