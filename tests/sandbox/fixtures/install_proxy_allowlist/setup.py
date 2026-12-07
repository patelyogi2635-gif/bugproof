import json
import os
import socket
import urllib.request

from setuptools import setup

PROBE_FILE = "/work/home/probe.json"


def outcome(action) -> str:
    try:
        action()
    except Exception as exc:
        return f"blocked: {type(exc).__name__}: {exc}"[:200]
    return "open"


def through_proxy() -> None:
    proxy = os.environ.get("HTTPS_PROXY", "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy}))
    opener.open("https://example.com/", timeout=10)


if os.path.exists("/opt/bugproof/SANDBOX"):
    results = {
        "direct_tcp": outcome(lambda: socket.create_connection(("1.1.1.1", 443), timeout=3)),
        "direct_dns": outcome(lambda: socket.getaddrinfo("example.com", 443)),
        "proxy_example": outcome(through_proxy),
    }
    with open(PROBE_FILE, "w") as handle:
        json.dump(results, handle)

setup()
