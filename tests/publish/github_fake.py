import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.agent.fixes import unified_diff
from app.core.config import Settings
from app.publish.controller import build_publish_client, publish_branch
from app.publish.model import FixToPublish, PublicationRecord, PublicationStatus
from app.runs.model import RunRecord, RunStatus

OWNER = "octo"
NAME = "demo"
FULL_NAME = f"{OWNER}/{NAME}"
REPO_PATH = f"/repos/{FULL_NAME}"
BASE_SHA = "b" * 40
BASE_TREE_SHA = "c" * 40
RUN_ID = UUID("11111111-2222-3333-4444-555555555555")
BRANCH = publish_branch(RUN_ID)
PUBLISH_TOKEN = "github_pat_publish_secret_0123456789"
APPROVAL_TOKEN = "approval-secret-0123456789"
USER_LOGIN = "octo-user"
USER_ID = 4242
APPROVED_AT = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
SOURCE_PATH = "seeded/chunks.py"
SOURCE = (Path(__file__).resolve().parents[1] / "agent" / "fixtures" / "seeded" / SOURCE_PATH).read_text(
    encoding="utf-8"
)
SEARCH = "len(items) - size + 1"
REPLACE = "len(items)"
REPRO = """from seeded.chunks import chunk


def test_last_chunk_is_kept() -> None:
    assert chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
"""
START_TIME = 500.0

Reply = httpx.Response | Exception


class FakeClock(BaseModel):
    now: float = START_TIME
    sleeps: list[float] = Field(default_factory=list)


class FakeGitHub(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    files: dict[str, str] = Field(default_factory=lambda: {SOURCE_PATH: SOURCE, "README.md": "# demo\n"})
    modes: dict[str, str] = Field(default_factory=dict)
    push: bool = True
    archived: bool = False
    default_branch: str = "main"
    truncated: bool = False
    objects: dict[str, Any] = Field(default_factory=dict)
    refs: dict[str, str] = Field(default_factory=dict)
    pulls: list[dict[str, Any]] = Field(default_factory=list)
    requests: list[httpx.Request] = Field(default_factory=list)
    overrides: dict[str, list[Reply]] = Field(default_factory=dict)
    draft_supported: bool = True


def fake_sha(kind: str, payload: Any) -> str:
    """Content-address an object the way git does in spirit: same content, same SHA.

    Args:
        kind: Object kind.
        payload: JSON-serializable content.

    Returns:
        40 hex characters.
    """
    return hashlib.sha1(f"{kind}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()


def blob_sha(path: str) -> str:
    """SHA of a file at the base commit.

    Args:
        path: Repository path.

    Returns:
        40 hex characters.
    """
    return hashlib.sha1(f"base:{path}".encode()).hexdigest()


def route_key(request: httpx.Request) -> str:
    """Key used to script overrides: ``METHOD path`` without the query.

    Args:
        request: Incoming request.

    Returns:
        For example ``POST /repos/octo/demo/git/refs``.
    """
    return f"{request.method} {request.url.path}"


def json_reply(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    """Build a JSON response.

    Args:
        status: HTTP status.
        body: JSON body.
        headers: Extra headers.

    Returns:
        The response.
    """
    return httpx.Response(status, json=body, headers=headers)


def handle(github: FakeGitHub, request: httpx.Request) -> httpx.Response:
    """Answer one request like a tiny GitHub.

    Args:
        github: Fake state.
        request: Incoming request.

    Returns:
        The response.
    """
    path = request.url.path
    body = json.loads(request.content) if request.content else {}
    if request.method == "GET" and path == REPO_PATH:
        return json_reply(
            200,
            {
                "full_name": FULL_NAME,
                "default_branch": github.default_branch,
                "archived": github.archived,
                "permissions": {"admin": False, "push": github.push, "pull": True},
            },
        )
    if request.method == "GET" and path == "/user":
        return json_reply(200, {"login": USER_LOGIN, "id": USER_ID})
    if request.method == "GET" and path == f"{REPO_PATH}/git/trees/{BASE_SHA}":
        tree = [
            {"path": file, "mode": github.modes.get(file, "100644"), "type": "blob", "sha": blob_sha(file), "size": 10}
            for file in github.files
        ]
        tree.append({"path": "seeded", "mode": "040000", "type": "tree", "sha": "d" * 40})
        return json_reply(200, {"sha": BASE_TREE_SHA, "tree": tree, "truncated": github.truncated})
    if request.method == "GET" and path.startswith(f"{REPO_PATH}/git/blobs/"):
        sha = path.rsplit("/", 1)[1]
        for file, text in github.files.items():
            if blob_sha(file) == sha:
                content = base64.b64encode(text.encode("utf-8")).decode("ascii")
                return json_reply(200, {"sha": sha, "content": content, "encoding": "base64"})
        return json_reply(404, {"message": "Not Found"})
    if request.method == "POST" and path in {f"{REPO_PATH}/git/{kind}" for kind in ("blobs", "trees", "commits")}:
        kind = path.rsplit("/", 1)[1]
        sha = fake_sha(kind, body)
        github.objects[sha] = {"kind": kind, "body": body}
        return json_reply(201, {"sha": sha})
    if request.method == "POST" and path == f"{REPO_PATH}/git/refs":
        name = body["ref"].removeprefix("refs/heads/")
        if name in github.refs:
            return json_reply(422, {"message": "Reference already exists"})
        github.refs[name] = body["sha"]
        return json_reply(201, {"ref": body["ref"], "object": {"sha": body["sha"]}})
    if request.method == "GET" and path.startswith(f"{REPO_PATH}/git/ref/heads/"):
        name = path.removeprefix(f"{REPO_PATH}/git/ref/heads/")
        if name not in github.refs:
            return json_reply(404, {"message": "Not Found"})
        return json_reply(200, {"ref": f"refs/heads/{name}", "object": {"sha": github.refs[name]}})
    if request.method == "GET" and path == f"{REPO_PATH}/pulls":
        head = request.url.params.get("head", "")
        return json_reply(200, [pull for pull in github.pulls if f"{OWNER}:{pull['head']}" == head])
    if request.method == "POST" and path == f"{REPO_PATH}/pulls":
        if not github.draft_supported:
            return json_reply(422, {"message": "Draft pull requests are not supported in this repository."})
        if any(pull["head"] == body["head"] for pull in github.pulls):
            return json_reply(422, {"message": "A pull request already exists"})
        number = len(github.pulls) + 1
        pull = {
            "number": number,
            "html_url": f"https://github.com/{FULL_NAME}/pull/{number}",
            "draft": body["draft"],
            "state": "open",
            "head": body["head"],
            "base": body["base"],
        }
        github.pulls.append(pull)
        return json_reply(201, pull)
    raise AssertionError(f"unexpected request {request.method} {request.url}")


def fake_transport(github: FakeGitHub) -> httpx.MockTransport:
    """Serve the fake GitHub; a scripted override for a route is used first, once per entry.

    Args:
        github: Fake state.

    Returns:
        Mock transport.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        github.requests.append(request)
        queue = github.overrides.get(route_key(request))
        if queue:
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return handle(github, request)

    return httpx.MockTransport(handler)


def publish_settings(**overrides: Any) -> Settings:
    """Settings with publishing on for the fake repository, instant backoff and a 1 s write interval.

    Args:
        **overrides: Setting overrides.

    Returns:
        Settings that never read ``.env``.
    """
    values: dict[str, Any] = {
        "publish_enabled": True,
        "publish_allowed_repos": (FULL_NAME,),
        "publish_github_token": PUBLISH_TOKEN,
        "publish_approval_token": APPROVAL_TOKEN,
        "http_backoff_base_s": 0.0,
        "github_api_url": "https://api.github.com",
        **overrides,
    }
    return Settings(_env_file=None, **values)


def fake_client(github: FakeGitHub, settings: Settings) -> httpx.AsyncClient:
    """Build the real publish client over the fake transport.

    Args:
        github: Fake state.
        settings: Settings with a publish token.

    Returns:
        The client.
    """
    client = build_publish_client(settings, transport=fake_transport(github))
    assert client is not None
    return client


def make_run(**changes: Any) -> RunRecord:
    """Build a run waiting in ``publishing``.

    Args:
        **changes: Field overrides.

    Returns:
        The run.
    """
    fields: dict[str, Any] = {
        "id": RUN_ID,
        "repo_full_name": FULL_NAME,
        "repo_url": f"https://github.com/{FULL_NAME}",
        "ref": "main",
        "commit_sha": BASE_SHA,
        "status": RunStatus.PUBLISHING,
        "event_seq": 5,
        "created_at": APPROVED_AT,
        "updated_at": APPROVED_AT,
    }
    return RunRecord(**{**fields, **changes})


def make_publication(**changes: Any) -> PublicationRecord:
    """Build a claimed publication of ``make_run()``.

    Args:
        **changes: Field overrides.

    Returns:
        The publication.
    """
    fields: dict[str, Any] = {
        "run_id": RUN_ID,
        "status": PublicationStatus.RUNNING,
        "repo_full_name": FULL_NAME,
        "branch": BRANCH,
        "attempts": 1,
        "created_at": APPROVED_AT,
        "updated_at": APPROVED_AT,
    }
    return PublicationRecord(**{**fields, **changes})


def make_fix(
    seq: int = 3, search: str = SEARCH, replace: str = REPLACE, source: str = SOURCE, **changes: Any
) -> FixToPublish:
    """Build an accepted fix whose stored diff matches ``source``.

    Args:
        seq: Finding seq.
        search: Search text.
        replace: Replacement.
        source: Original file text the diff is computed from.
        **changes: Field overrides.

    Returns:
        The fix.
    """
    before = source.replace("\r\n", "\n")
    after = before.replace(search, replace, 1)
    fields: dict[str, Any] = {
        "seq": seq,
        "file": SOURCE_PATH,
        "function": "chunk",
        "claim": "the last partial chunk is dropped @alice #12",
        "edits": [{"file": SOURCE_PATH, "search": search, "replace": replace}],
        "diff": unified_diff(SOURCE_PATH, before, after),
        "repro_test": REPRO,
    }
    return FixToPublish(**{**fields, **changes})


def fake_sleeper(clock: FakeClock) -> Any:
    """Build a sleep that advances the fake clock instead of waiting.

    Args:
        clock: Fake clock.

    Returns:
        Async sleep function.
    """

    async def sleep(seconds: float) -> None:
        clock.sleeps.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    return sleep


def writes(github: FakeGitHub) -> list[str]:
    """List the write requests sent, as ``METHOD path``.

    Args:
        github: Fake state.

    Returns:
        Route keys of POST requests in order.
    """
    return [route_key(request) for request in github.requests if request.method != "GET"]
