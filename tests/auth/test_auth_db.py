import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.controller import build_oauth_client, hash_secret, login_cookie_name, session_cookie_name
from app.auth.repository import login_states, sessions, users
from app.auth.routers import get_oauth_client
from app.core.config import Settings
from app.core.db import transaction
from app.main import create_app, lifespan
from app.repos.routers import get_github_client
from app.runs.repository import insert_run, runs
from tests.auth.helpers import UI_ORIGIN, create_user, open_session
from tests.repos.github_fakes import REPO_URL, SHA, fake_github_client, happy_routes, scripted_handler

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-0123456789"
SERVER_PAT = "server-pat-0123456789abcdef"
USER_TOKEN = "gho_user_token_0123456789"
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"
REVOKE_URL = f"https://api.github.com/applications/{CLIENT_ID}/token"
CODE = "code-0123456789abcdef"
ORIGIN = {"Origin": UI_ORIGIN}
Replies = dict[str, list[httpx.Response]]


def auth_db_settings(tmp_path: Path, database_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "workspace_root": tmp_path / "workspaces",
        "database_url": database_url,
        "http_backoff_base_s": 0.0,
        "github_token": SERVER_PAT,
        "auth_github_client_id": CLIENT_ID,
        "auth_github_client_secret": CLIENT_SECRET,
        "auth_admin_github_logins": "root",
        **overrides,
    }
    return Settings(_env_file=None, **values)


def github_user(github_id: int = 42, login: str = "alice") -> httpx.Response:
    return httpx.Response(200, json={"id": github_id, "login": login, "name": "<script>x</script>"})


def happy_oauth() -> Replies:
    return {
        f"POST {TOKEN_URL}": [httpx.Response(200, json={"access_token": USER_TOKEN, "token_type": "bearer"})],
        f"GET {USER_URL}": [github_user()],
        f"DELETE {REVOKE_URL}": [httpx.Response(204)],
    }


def oauth_handler(replies: Replies, calls: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        queue = replies.get(f"{request.method} {request.url.copy_with(query=None)}")
        if not queue:
            return httpx.Response(404, json={"message": "Not Found"})
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return handler


@pytest.fixture
def settings(tmp_path: Path, migrated_database_url: str) -> Settings:
    return auth_db_settings(tmp_path, migrated_database_url)


@pytest.fixture
def oauth_replies() -> Replies:
    return happy_oauth()


@pytest.fixture
def oauth_calls() -> list[httpx.Request]:
    return []


@pytest.fixture
async def api(
    app: FastAPI, settings: Settings, db_engine: AsyncEngine, oauth_replies: Replies, oauth_calls: list
) -> AsyncIterator[AsyncClient]:
    async with (
        lifespan(app),
        build_oauth_client(settings, httpx.MockTransport(oauth_handler(oauth_replies, oauth_calls))) as oauth,
        fake_github_client(settings, scripted_handler(happy_routes(), [])) as github,
    ):
        app.dependency_overrides[get_oauth_client] = lambda: oauth
        app.dependency_overrides[get_github_client] = lambda: github
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
            yield client
    app.dependency_overrides.clear()


async def start(api: AsyncClient) -> tuple[str, dict[str, list[str]]]:
    response = await api.get("/auth/login")
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return query["state"][0], query


async def log_in(api: AsyncClient) -> str:
    state, _ = await start(api)
    response = await api.get("/auth/callback", params={"code": CODE, "state": state})
    assert response.headers["location"] == f"{UI_ORIGIN}/runs", response.headers["location"]
    me = await api.get("/auth/me")
    assert me.status_code == 200
    return me.json()["csrf_token"]


def login_error(response: httpx.Response) -> str | None:
    assert response.status_code == 303
    return parse_qs(urlsplit(response.headers["location"]).query).get("login_error", [None])[0]


async def count(engine: AsyncEngine, table: Any) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(table))).scalar_one()


async def test_login_flow_sets_a_session_and_never_leaks_tokens(
    api: AsyncClient, settings: Settings, db_engine: AsyncEngine, oauth_calls: list[httpx.Request]
) -> None:
    state, query = await start(api)
    response = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert response.status_code == 303 and response.headers["location"] == f"{UI_ORIGIN}/runs"
    set_cookies = response.headers.get_list("set-cookie")
    session_header = next(h for h in set_cookies if h.startswith(session_cookie_name(settings) + "="))
    assert "secure" in session_header.lower() and "httponly" in session_header.lower()
    assert any(h.startswith(login_cookie_name(settings) + '=""') or "max-age=0" in h.lower() for h in set_cookies)
    token_request, user_request, revoke_request = oauth_calls
    form = parse_qs(token_request.content.decode())
    verifier = form["code_verifier"][0]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert query["code_challenge"] == [expected]
    assert form["client_secret"] == [CLIENT_SECRET] and form["code"] == [CODE]
    assert user_request.headers["authorization"] == f"Bearer {USER_TOKEN}"
    assert json.loads(revoke_request.content) == {"access_token": USER_TOKEN}
    for request in oauth_calls:
        assert SERVER_PAT not in request.headers.get("authorization", "")
        assert SERVER_PAT.encode() not in request.content
    me = (await api.get("/auth/me")).json()
    assert (me["login"], me["github_id"], me["is_admin"]) == ("alice", 42, False)
    assert USER_TOKEN not in json.dumps(me)
    session_id = api.cookies[session_cookie_name(settings)]
    async with db_engine.connect() as conn:
        stored = (await conn.execute(select(sessions.c.id_hash))).scalars().all()
    assert stored == [hash_secret(session_id)]
    assert await count(db_engine, login_states) == 0


async def test_a_state_works_only_once(api: AsyncClient, settings: Settings, db_engine: AsyncEngine) -> None:
    state, _ = await start(api)
    first = await api.get("/auth/callback", params={"code": CODE, "state": state})
    api.cookies.set(login_cookie_name(settings), state)

    replay = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert login_error(first) is None
    assert login_error(replay) == "login_failed"
    assert await count(db_engine, sessions) == 1


@pytest.mark.parametrize(
    "params", [{}, {"code": CODE}, {"state": "x" * 43}, {"code": CODE, "state": "other-state-0123456789abcdef"}]
)
async def test_missing_or_foreign_state_is_refused(
    api: AsyncClient, db_engine: AsyncEngine, params: dict[str, str], oauth_calls: list
) -> None:
    await start(api)

    response = await api.get("/auth/callback", params=params)

    assert login_error(response) == "login_failed"
    assert oauth_calls == []
    assert await count(db_engine, sessions) == 0


async def test_state_without_the_login_cookie_is_refused(api: AsyncClient, settings: Settings) -> None:
    state, _ = await start(api)
    api.cookies.delete(login_cookie_name(settings))

    response = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert login_error(response) == "login_failed"


async def test_expired_state_is_refused(api: AsyncClient, db_engine: AsyncEngine) -> None:
    state, _ = await start(api)
    async with db_engine.begin() as conn:
        await conn.execute(update(login_states).values(expires_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 0, 1)))

    response = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert login_error(response) == "login_failed"


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (httpx.Response(200, json={"error": "bad_verification_code"}), "login_failed"),
        (httpx.Response(500, text="boom"), "upstream_failed"),
        (httpx.Response(200, text="not json"), "upstream_failed"),
    ],
)
async def test_refused_or_failed_code_exchange(
    api: AsyncClient, db_engine: AsyncEngine, oauth_replies: Replies, reply: httpx.Response, expected: str
) -> None:
    oauth_replies[f"POST {TOKEN_URL}"] = [reply]
    state, _ = await start(api)

    response = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert login_error(response) == expected
    assert await count(db_engine, sessions) == 0


async def test_github_profile_failure_still_revokes_the_token(
    api: AsyncClient, oauth_replies: Replies, oauth_calls: list[httpx.Request]
) -> None:
    oauth_replies[f"GET {USER_URL}"] = [httpx.Response(502)]
    state, _ = await start(api)

    response = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert login_error(response) == "upstream_failed"
    assert [request.method for request in oauth_calls] == ["POST", "GET", "DELETE"]


async def test_login_not_on_the_allowlist_gets_no_session(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str, oauth_replies: Replies
) -> None:
    settings = auth_db_settings(tmp_path, migrated_database_url, auth_allowed_github_logins="bob")
    app = create_app(settings)
    async with (
        lifespan(app),
        build_oauth_client(settings, httpx.MockTransport(oauth_handler(oauth_replies, []))) as oauth,
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api,
    ):
        app.dependency_overrides[get_oauth_client] = lambda: oauth
        state, _ = await start(api)
        response = await api.get("/auth/callback", params={"code": CODE, "state": state})

    assert login_error(response) == "login_not_allowed"
    assert await count(db_engine, sessions) == 0 and await count(db_engine, users) == 0


async def test_login_without_oauth_settings_says_so(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    app = create_app(Settings(_env_file=None, workspace_root=tmp_path / "w", database_url=migrated_database_url))
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        response = await api.get("/auth/login")

    assert login_error(response) == "auth_not_configured"


async def test_a_new_login_replaces_the_old_session(
    api: AsyncClient, settings: Settings, db_engine: AsyncEngine
) -> None:
    await log_in(api)
    first = api.cookies[session_cookie_name(settings)]

    await log_in(api)

    second = api.cookies[session_cookie_name(settings)]
    async with db_engine.connect() as conn:
        stored = (await conn.execute(select(sessions.c.id_hash))).scalars().all()
    assert first != second and stored == [hash_secret(second)]


async def test_logout_needs_csrf_and_ends_the_session(api: AsyncClient, db_engine: AsyncEngine) -> None:
    csrf = await log_in(api)

    no_origin = await api.post("/auth/logout", headers={"X-CSRF-Token": csrf})
    no_token = await api.post("/auth/logout", headers=ORIGIN)
    wrong_origin = await api.post("/auth/logout", headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf})
    done = await api.post("/auth/logout", headers=ORIGIN | {"X-CSRF-Token": csrf})

    assert [r.status_code for r in (no_origin, no_token, wrong_origin)] == [403, 403, 403]
    assert [r.json()["error"]["details"]["reason"] for r in (no_origin, no_token, wrong_origin)] == [
        "origin",
        "token",
        "origin",
    ]
    assert done.status_code == 204
    assert (await api.get("/auth/me")).status_code == 401
    assert await count(db_engine, sessions) == 0


@pytest.mark.parametrize("column", ["expires_at", "last_seen_at"])
async def test_expired_or_idle_session_is_401(api: AsyncClient, db_engine: AsyncEngine, column: str) -> None:
    await log_in(api)
    async with db_engine.begin() as conn:
        await conn.execute(update(sessions).values({column: func.now() - func.make_interval(0, 0, 0, 30)}))

    assert (await api.get("/auth/me")).status_code == 401


async def test_forged_session_cookie_is_401(api: AsyncClient, settings: Settings) -> None:
    api.cookies.set(session_cookie_name(settings), "forged-session-0123456789abcdef")

    assert (await api.get("/auth/me")).status_code == 401


async def test_removing_a_login_from_the_allowlist_ends_its_access(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    settings = auth_db_settings(tmp_path, migrated_database_url, auth_allowed_github_logins="bob")
    session_id, _ = await open_session(db_engine, settings, "alice", 42)
    app = create_app(settings)
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        api.cookies.set(session_cookie_name(settings), session_id)
        response = await api.get("/auth/me")

    assert response.status_code == 401


async def test_plain_cookie_mode_uses_the_unprefixed_name(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    settings = auth_db_settings(tmp_path, migrated_database_url, auth_cookie_secure=False)
    app = create_app(settings)
    async with (
        lifespan(app),
        build_oauth_client(settings, httpx.MockTransport(oauth_handler(happy_oauth(), []))) as oauth,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api,
    ):
        app.dependency_overrides[get_oauth_client] = lambda: oauth
        state, _ = await start(api)
        response = await api.get("/auth/callback", params={"code": CODE, "state": state})
        me = await api.get("/auth/me")

    session_header = next(h for h in response.headers.get_list("set-cookie") if h.startswith("bugproof_session="))
    assert "secure" not in session_header.lower()
    assert me.status_code == 200


async def run_of(engine: AsyncEngine, settings: Settings, owner_id: UUID | None) -> UUID:
    run_id = uuid4()
    async with transaction(engine, settings) as conn:
        await insert_run(conn, run_id, "octo/demo", "https://github.com/octo/demo", "main", "a" * 40, owner_id)
    return run_id


async def as_session(api: AsyncClient, settings: Settings, engine: AsyncEngine, login: str, github_id: int) -> str:
    session_id, csrf = await open_session(engine, settings, login, github_id)
    api.cookies.set(session_cookie_name(settings), session_id)
    return csrf


RUN_READS = ["", "/events", "/map", "/baseline", "/findings", "/findings/1", "/report", "/publication"]


async def test_someone_elses_run_looks_missing(api: AsyncClient, settings: Settings, db_engine: AsyncEngine) -> None:
    alice = await create_user(db_engine, settings, "alice", 42)
    run_id = await run_of(db_engine, settings, alice.id)
    csrf = await as_session(api, settings, db_engine, "bob", 43)
    headers = ORIGIN | {"X-CSRF-Token": csrf}

    for suffix in RUN_READS:
        theirs = await api.get(f"/runs/{run_id}{suffix}")
        missing = await api.get(f"/runs/{uuid4()}{suffix}")
        assert (theirs.status_code, theirs.json()["error"]["code"]) == (404, "run_not_found"), suffix
        assert (missing.status_code, missing.json()["error"]["code"]) == (404, "run_not_found"), suffix
    for action in ("approve", "reject"):
        assert (await api.post(f"/runs/{run_id}/{action}", headers=headers)).status_code == 404
    assert (await api.get("/runs")).json()["items"] == []


async def test_owner_and_admin_see_the_run(api: AsyncClient, settings: Settings, db_engine: AsyncEngine) -> None:
    alice = await create_user(db_engine, settings, "alice", 42)
    mine = await run_of(db_engine, settings, alice.id)
    ownerless = await run_of(db_engine, settings, None)

    await as_session(api, settings, db_engine, "alice", 42)
    alice_view = [item["id"] for item in (await api.get("/runs")).json()["items"]]
    alice_ownerless = await api.get(f"/runs/{ownerless}")
    await as_session(api, settings, db_engine, "root", 1)
    admin_view = {item["id"] for item in (await api.get("/runs")).json()["items"]}

    assert alice_view == [str(mine)] and alice_ownerless.status_code == 404
    assert admin_view == {str(mine), str(ownerless)}
    assert (await api.get(f"/runs/{mine}")).status_code == 200


async def test_creating_a_run_needs_csrf_and_sets_the_owner(
    api: AsyncClient, settings: Settings, db_engine: AsyncEngine
) -> None:
    csrf = await as_session(api, settings, db_engine, "alice", 42)

    blocked = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN)
    created = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": csrf})

    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "csrf_failed"
    assert created.status_code == 201 and created.json()["commit_sha"] == SHA
    async with db_engine.connect() as conn:
        owner_login = (await conn.execute(select(users.c.login).join(runs, runs.c.owner_id == users.c.id))).scalar_one()
    assert owner_login == "alice"


async def test_two_users_never_share_a_run(api: AsyncClient, settings: Settings, db_engine: AsyncEngine) -> None:
    alice_csrf = await as_session(api, settings, db_engine, "alice", 42)
    alice = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": alice_csrf})
    alice_again = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": alice_csrf})
    bob_csrf = await as_session(api, settings, db_engine, "bob", 43)
    bob = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": bob_csrf})

    assert (alice.status_code, alice_again.status_code, bob.status_code) == (201, 200, 201)
    assert alice_again.json()["id"] == alice.json()["id"] != bob.json()["id"]


async def test_ten_concurrent_posts_at_quota_one_create_one_run(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    settings = auth_db_settings(tmp_path, migrated_database_url, runs_per_user_per_day=1, run_dedupe_window_s=0)
    app = create_app(settings)
    session_id, csrf = await open_session(db_engine, settings, "alice", 42)
    async with (
        lifespan(app),
        fake_github_client(settings, scripted_handler(happy_routes(), [])) as github,
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api,
    ):
        app.dependency_overrides[get_github_client] = lambda: github
        api.cookies.set(session_cookie_name(settings), session_id)
        headers = ORIGIN | {"X-CSRF-Token": csrf}
        responses = await asyncio.gather(
            *(api.post("/runs", json={"repo_url": REPO_URL}, headers=headers) for _ in range(10))
        )
        quota = (await api.get("/runs/quota")).json()

    assert sorted(response.status_code for response in responses) == [201] + [429] * 9
    refused = next(response for response in responses if response.status_code == 429)
    assert refused.json()["error"]["code"] == "quota_exceeded"
    assert int(refused.headers["retry-after"]) >= 1
    assert await count(db_engine, runs) == 1
    assert (quota["used_today"], quota["per_day"], quota["remaining"]) == (1, 1, 0)


async def test_global_quota_stops_everyone_but_reuse_still_works(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    settings = auth_db_settings(tmp_path, migrated_database_url, runs_global_per_day=1)
    app = create_app(settings)
    async with (
        lifespan(app),
        fake_github_client(settings, scripted_handler(happy_routes(), [])) as github,
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api,
    ):
        app.dependency_overrides[get_github_client] = lambda: github
        alice_csrf = await as_session(api, settings, db_engine, "alice", 42)
        first = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": alice_csrf})
        reused = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": alice_csrf})
        bob_csrf = await as_session(api, settings, db_engine, "root", 1)
        admin = await api.post("/runs", json={"repo_url": REPO_URL}, headers=ORIGIN | {"X-CSRF-Token": bob_csrf})

    assert (first.status_code, reused.status_code, admin.status_code) == (201, 200, 429)
    assert admin.json()["error"]["details"]["scope"] == "global"


async def test_admin_skips_the_per_user_quota(
    db_engine: AsyncEngine, tmp_path: Path, migrated_database_url: str
) -> None:
    settings = auth_db_settings(tmp_path, migrated_database_url, runs_per_user_per_day=1, run_dedupe_window_s=0)
    app = create_app(settings)
    async with (
        lifespan(app),
        fake_github_client(settings, scripted_handler(happy_routes(), [])) as github,
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api,
    ):
        app.dependency_overrides[get_github_client] = lambda: github
        csrf = await as_session(api, settings, db_engine, "root", 1)
        headers = ORIGIN | {"X-CSRF-Token": csrf}
        statuses = [(await api.post("/runs", json={"repo_url": REPO_URL}, headers=headers)).status_code for _ in "ab"]
        quota = (await api.get("/runs/quota")).json()

    assert statuses == [201, 201]
    assert quota["per_day"] is None and quota["remaining"] is None


async def test_per_user_stream_cap(api: AsyncClient, app: FastAPI, settings: Settings, db_engine: AsyncEngine) -> None:
    alice = await create_user(db_engine, settings, "alice", 42)
    run_id = await run_of(db_engine, settings, alice.id)
    await as_session(api, settings, db_engine, "alice", 42)
    app.state.sse_streams.update((alice.id, object()) for _ in range(settings.sse_streams_per_user))

    response = await api.get(f"/runs/{run_id}/events")

    assert response.status_code == 503
    assert response.json()["error"]["details"]["scope"] == "user"
