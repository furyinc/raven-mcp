"""The hosted HTTP server, in-process: real HTTP requests into the ASGI app, with
the Raven API faked by httpx. Each request carries its own user's bearer token."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from mcp import Client

from raven_mcp import hosted
from raven_mcp.api import RavenApi
from raven_mcp.config import ConfigError, Settings, check_api_url
from raven_mcp.hosted import HttpSettings, build_http_app
from raven_mcp.server import build_server

API_URL = "https://raven.test/api/v1"
# Two people, each with their own token.
USERS = {
    "token-ali": {"id": "u1", "display_name": "Ali", "username": "ali", "timezone": "Asia/Tashkent",
                  "email": "ali@example.com"},
    "token-vali": {"id": "u2", "display_name": "Vali", "username": "vali", "timezone": "Europe/Berlin",
                   "email": "vali@example.com"},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
METADATA_URL = "https://raven.uz/.well-known/oauth-protected-resource/mcp"


def bearer(request: httpx.Request) -> str:
    return request.headers.get("authorization", "").removeprefix("Bearer ")


async def raven_api(request: httpx.Request) -> httpx.Response:
    """Answers as whoever the bearer token belongs to. The pause lets concurrent
    requests overlap, which is what the two-user test needs."""
    await asyncio.sleep(0.01)
    user = USERS.get(bearer(request))
    if user is None:
        return httpx.Response(401, json={"detail": "Could not validate credentials"})
    path = request.url.path.removeprefix("/api/v1")
    if path == "/users/me":
        return httpx.Response(200, json=user)
    if path == "/tasks/":
        return httpx.Response(200, json=[
            {"id": f"task-of-{user['username']}", "title": f"{user['display_name']}'s task",
             "status": "todo"}
        ])
    return httpx.Response(404, json={"detail": "nope"})


@asynccontextmanager
async def running(handler: Any = raven_api, env: dict[str, str] | None = None):
    """The app with its lifespan started, an HTTP client into it, and the
    requests the Raven API received."""
    seen: list[httpx.Request] = []

    async def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return await handler(request)

    settings = HttpSettings.from_env({"RAVEN_API_URL": API_URL, **(env or {})})
    app = build_http_app(settings, transport=httpx.MockTransport(record))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://raven.uz"
        ) as http:
            yield http, seen


async def rpc(
    http: httpx.AsyncClient, token: str | None, method: str, params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    return await http.post("/mcp", json=body, headers={**MCP_HEADERS, **auth, **(headers or {})})


async def call_tool(http: httpx.AsyncClient, token: str, name: str, args: dict[str, Any]) -> Any:
    resp = await rpc(http, token, "tools/call", {"name": name, "arguments": args})
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


# ── Who gets in ────────────────────────────────────────────────────────────


async def test_no_token_is_refused_and_told_where_the_metadata_is() -> None:
    async with running() as (http, seen):
        resp = await rpc(http, None, "tools/list")
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="{METADATA_URL}"' in challenge
    assert seen == []  # nothing to check, so Raven is not asked


async def test_bad_token_is_refused() -> None:
    async with running() as (http, _):
        resp = await rpc(http, "made-up", "tools/list")
    assert resp.status_code == 401
    assert f'resource_metadata="{METADATA_URL}"' in resp.headers["www-authenticate"]


async def test_good_token_initializes_and_lists_tools_without_sign_in() -> None:
    async with running() as (http, _):
        init = await rpc(http, "token-ali", "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        })
        listed = await rpc(http, "token-ali", "tools/list")
    assert init.status_code == 200 and init.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in init.headers  # stateless: nothing to remember
    result = init.json()["result"]
    assert result["serverInfo"]["name"] == "raven"
    assert "raven_sign_in" not in result["instructions"]
    assert "reconnect Raven" in result["instructions"]

    assert listed.status_code == 200
    names = [t["name"] for t in listed.json()["result"]["tools"]]
    assert "raven_sign_in" not in names and "raven_sign_out" not in names
    assert "raven_get_profile" in names and "raven_create_task" in names
    assert "raven_sign_in" not in listed.text  # no description points at it either


async def test_stdio_tool_list_is_unchanged() -> None:
    server = build_server(lambda: RavenApi(
        Settings(api_url=API_URL, access_token="t"), transport=httpx.MockTransport(raven_api)))
    async with Client(server) as client:
        names = [t.name for t in (await client.list_tools()).tools]
    assert "call raven_sign_in" in server.instructions
    assert names == [
        "raven_sign_in", "raven_sign_out", "raven_help", "raven_get_profile", "raven_list_tasks",
        "raven_get_task", "raven_create_task", "raven_update_task", "raven_list_projects",
        "raven_get_project", "raven_create_project", "raven_update_project",
        "raven_list_task_recipients", "raven_offer_task", "raven_list_task_offers",
        "raven_accept_task_offer", "raven_decline_task_offer",
    ]


# ── Each request acts as its own user ──────────────────────────────────────


async def test_a_tool_call_sends_the_callers_bearer_to_raven() -> None:
    async with running() as (http, seen):
        result = await call_tool(http, "token-ali", "raven_get_profile", {})
    assert result["structuredContent"]["username"] == "ali"
    assert "email" not in result["structuredContent"]
    assert seen and all(r.headers["authorization"] == "Bearer token-ali" for r in seen)


async def test_two_tokens_get_two_users_data() -> None:
    async with running() as (http, _):
        ali = await call_tool(http, "token-ali", "raven_list_tasks", {})
        vali = await call_tool(http, "token-vali", "raven_list_tasks", {})
    assert [t["id"] for t in ali["structuredContent"]["result"]] == ["task-of-ali"]
    assert [t["id"] for t in vali["structuredContent"]["result"]] == ["task-of-vali"]


async def test_concurrent_requests_never_share_a_token() -> None:
    """Forty overlapping calls, alternating between two users. Each answer must be
    its caller's own, and no request to Raven may carry a token other than those two."""
    tokens = ["token-ali", "token-vali"] * 20
    async with running() as (http, seen):
        results = await asyncio.gather(
            *(call_tool(http, t, "raven_get_profile", {}) for t in tokens)
        )
    for token, result in zip(tokens, results, strict=True):
        assert result["structuredContent"]["id"] == USERS[token]["id"]
    assert {bearer(r) for r in seen} == set(USERS)
    # Each of a user's twenty calls read the profile under that user's token
    # (plus the token checks, which also go to /users/me).
    reads = [bearer(r) for r in seen]
    assert reads.count("token-ali") >= 20 and reads.count("token-vali") >= 20


async def test_tool_reads_the_token_of_its_own_request_under_overlap() -> None:
    """The same proof from Raven's side: an answer is slow for one user and fast
    for the other, so their tool calls are in flight together."""
    async def uneven(request: httpx.Request) -> httpx.Response:
        if bearer(request) == "token-ali":
            await asyncio.sleep(0.05)
        return await raven_api(request)

    async with running(uneven) as (http, _):
        ali, vali = await asyncio.gather(
            call_tool(http, "token-ali", "raven_list_tasks", {}),
            call_tool(http, "token-vali", "raven_list_tasks", {}),
        )
    assert ali["structuredContent"]["result"][0]["id"] == "task-of-ali"
    assert vali["structuredContent"]["result"][0]["id"] == "task-of-vali"


async def test_cookies_from_one_users_answer_are_not_sent_for_the_next() -> None:
    async def sets_cookie(request: httpx.Request) -> httpx.Response:
        resp = await raven_api(request)
        resp.headers["set-cookie"] = f"session={bearer(request)}; Path=/"
        return resp

    async with running(sets_cookie) as (http, seen):
        await call_tool(http, "token-ali", "raven_get_profile", {})
        await call_tool(http, "token-vali", "raven_get_profile", {})
    assert all("cookie" not in r.headers for r in seen)


# ── When the token stops working ───────────────────────────────────────────


async def test_token_refused_inside_a_tool_says_to_reconnect_and_renews_nothing() -> None:
    async def refuses_tasks(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tasks/"):
            return httpx.Response(401, json={"detail": "expired"})
        return await raven_api(request)

    async with running(refuses_tasks) as (http, seen):
        result = await call_tool(http, "token-ali", "raven_list_tasks", {})
    text = result["content"][0]["text"]
    assert result["isError"]
    assert "connection to Raven has expired" in text and "reconnect Raven" in text
    assert "raven_sign_in" not in text
    assert not any(r.url.path.endswith("/auth/refresh") for r in seen)


async def test_help_does_not_point_at_a_sign_in_tool() -> None:
    async with running() as (http, _):
        index = await call_tool(http, "token-ali", "raven_help", {})
        answers = [
            await call_tool(http, "token-ali", "raven_help", {"topic": topic})
            for topic in ("sign-in", "errors", "scope", "connection has expired")
        ]
    assert "sign-in" in index["content"][0]["text"]
    for answer in answers:
        assert "raven_sign_in" not in answer["content"][0]["text"]
        assert "raven_sign_out" not in answer["content"][0]["text"]
    assert "reconnect Raven" in answers[1]["content"][0]["text"]


async def test_valid_token_is_checked_once_and_cached_by_its_hash() -> None:
    async with running() as (http, seen):
        for _ in range(3):
            assert (await rpc(http, "token-ali", "tools/list")).status_code == 200
    assert len(seen) == 1  # one check at /users/me, then the cache


async def test_cache_holds_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client = httpx.AsyncClient(base_url=API_URL, transport=httpx.MockTransport(raven_api))
    verifier = hosted.RavenTokenVerifier(client)
    granted = await verifier.verify_token("token-ali")
    assert granted is not None and granted.subject == "u1" and granted.scopes == ["mcp"]
    assert await verifier.verify_token("made-up") is None
    assert "token-ali" not in repr(verifier._cache) and "made-up" not in repr(verifier._cache)
    await client.aclose()


async def test_a_refusal_is_forgotten_after_a_few_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(hosted.time, "monotonic", lambda: now[0])
    accepted: set[str] = set()
    calls = []

    async def api(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if bearer(request) in accepted:
            return httpx.Response(200, json={"id": "u9"})
        return httpx.Response(401, json={"detail": "no"})

    client = httpx.AsyncClient(base_url=API_URL, transport=httpx.MockTransport(api))
    verifier = hosted.RavenTokenVerifier(client)
    assert await verifier.verify_token("new-token") is None
    accepted.add("new-token")
    assert await verifier.verify_token("new-token") is None  # still inside the short refusal
    assert len(calls) == 1
    now[0] += hosted.INVALID_SECONDS + 0.1
    assert await verifier.verify_token("new-token") is not None
    # A grant is trusted for a minute and then checked again.
    now[0] += hosted.VALID_SECONDS - 1
    await verifier.verify_token("new-token")
    assert len(calls) == 2
    now[0] += 2
    await verifier.verify_token("new-token")
    assert len(calls) == 3
    await client.aclose()


async def test_raven_being_down_is_not_reported_as_a_bad_token() -> None:
    async def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream")

    client = httpx.AsyncClient(base_url=API_URL, transport=httpx.MockTransport(down))
    verifier = hosted.RavenTokenVerifier(client)
    with pytest.raises(hosted.RavenUnavailable) as caught:
        await verifier.verify_token("token-ali")
    assert "token-ali" not in str(caught.value)
    assert verifier._cache == {}
    await client.aclose()


# ── The address it is served at ────────────────────────────────────────────


async def test_healthz_needs_no_token_and_does_not_call_raven() -> None:
    async with running() as (http, seen):
        resp = await http.get("/healthz", headers={"Host": "localhost:8080"})
    assert resp.status_code == 200 and resp.text == "ok"
    assert seen == []


async def test_resource_metadata_is_served_at_the_path_the_challenge_names() -> None:
    async with running() as (http, _):
        resp = await http.get("/.well-known/oauth-protected-resource/mcp")
    assert resp.status_code == 200
    assert resp.json() == {
        "resource": "https://raven.uz/mcp",
        "authorization_servers": ["https://raven.uz"],
        "scopes_supported": ["mcp"],
        "bearer_methods_supported": ["header"],
    }


async def test_get_on_the_mcp_path_is_405_not_an_open_stream() -> None:
    async with running() as (http, _):
        resp = await http.get("/mcp", headers={"Authorization": "Bearer token-ali"})
    assert resp.status_code == 405 and resp.headers["allow"] == "POST"


async def test_proxied_hosts_are_accepted_and_others_refused() -> None:
    async with running() as (http, _):
        for host in ("raven.uz", "mcp:8080", "mcp", "localhost:8080", "127.0.0.1:8080"):
            resp = await rpc(http, "token-ali", "tools/list", headers={"Host": host})
            assert resp.status_code == 200, host
        resp = await rpc(http, "token-ali", "tools/list", headers={"Host": "evil.example"})
    assert resp.status_code == 421


async def test_allowed_hosts_come_from_the_environment() -> None:
    env = {"RAVEN_MCP_ALLOWED_HOSTS": "mcp.internal:*, edge.example"}
    async with running(env=env) as (http, _):
        ok = await rpc(http, "token-ali", "tools/list", headers={"Host": "mcp.internal:9000"})
        also = await rpc(http, "token-ali", "tools/list", headers={"Host": "edge.example"})
        refused = await rpc(http, "token-ali", "tools/list", headers={"Host": "raven.uz"})
    assert (ok.status_code, also.status_code, refused.status_code) == (200, 200, 421)


def test_settings_defaults_and_overrides() -> None:
    s = HttpSettings.from_env({})
    assert s.api_url == "https://api.raven.uz/api/v1"
    assert s.resource_url == "https://raven.uz/mcp" and s.issuer_url == "https://raven.uz"
    assert s.allowed_hosts == [
        "raven.uz", "localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "mcp", "mcp:*"
    ]
    assert s.allowed_origins == ["https://raven.uz"]

    s = HttpSettings.from_env({
        "RAVEN_MCP_RESOURCE_URL": "https://mcp.example.org/mcp",
        "RAVEN_MCP_ISSUER_URL": "https://id.example.org",
    })
    assert s.allowed_hosts[0] == "mcp.example.org"
    assert s.allowed_origins == ["https://id.example.org", "https://mcp.example.org"]

    with pytest.raises(ConfigError):
        HttpSettings.from_env({"RAVEN_MCP_RESOURCE_URL": "raven.uz/mcp"})
    with pytest.raises(ConfigError):  # a bearer token never travels over plain http
        HttpSettings.from_env({"RAVEN_API_URL": "http://api.internal/api/v1"})


def test_plain_http_to_a_listed_internal_host_is_for_the_http_server_only() -> None:
    internal = "http://api:8000/api/v1"
    # serve-http: the default list is the one name "api".
    assert HttpSettings.from_env({"RAVEN_API_URL": internal}).api_url == internal
    named = {"RAVEN_API_URL": "http://backend:8000/api/v1",
             "RAVEN_MCP_INTERNAL_API_HOSTS": "backend, api"}
    assert HttpSettings.from_env(named).api_url == "http://backend:8000/api/v1"
    # Anything not listed is still https only, and an empty list allows none.
    with pytest.raises(ConfigError):
        HttpSettings.from_env({"RAVEN_API_URL": "http://backend:8000/api/v1"})
    with pytest.raises(ConfigError):
        HttpSettings.from_env({"RAVEN_API_URL": "http://api.raven.uz/api/v1"})
    with pytest.raises(ConfigError):
        HttpSettings.from_env({"RAVEN_API_URL": internal, "RAVEN_MCP_INTERNAL_API_HOSTS": ""})

    # stdio: the same address is refused, whatever the variable says.
    stdio_env = {"RAVEN_API_URL": internal, "RAVEN_ACCESS_TOKEN": "t",
                 "RAVEN_MCP_INTERNAL_API_HOSTS": "api"}
    with pytest.raises(ConfigError):
        Settings.from_env(stdio_env)
    with pytest.raises(ConfigError):
        check_api_url(internal)


async def test_tools_reach_an_internal_api_address() -> None:
    env = {"RAVEN_API_URL": "http://api:8000/api/v1"}
    async with running(env=env) as (http, seen):
        result = await call_tool(http, "token-ali", "raven_get_profile", {})
    assert result["structuredContent"]["username"] == "ali"
    assert all(str(r.url).startswith("http://api:8000/api/v1/") for r in seen)


def test_serve_http_is_a_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from raven_mcp import __main__ as entry

    started: list[tuple[str, int]] = []
    monkeypatch.setattr(hosted, "serve_http", lambda host, port: started.append((host, port)) or 0)
    with pytest.raises(SystemExit) as done:
        entry.main(["serve-http", "--host", "0.0.0.0", "--port", "9000"])
    assert done.value.code == 0 and started == [("0.0.0.0", 9000)]
    with pytest.raises(SystemExit):
        entry.main(["serve-http"])
    assert started[-1] == ("127.0.0.1", 8080)
