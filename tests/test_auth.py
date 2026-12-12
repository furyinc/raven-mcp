"""Sign-in storage, `raven-mcp login`, and silent renewal of an expired access token."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import httpx
import pytest

from raven_mcp import cli
from raven_mcp.api import RavenApi, RavenApiError
from raven_mcp.config import ConfigError, SessionStore, Settings, StoredSession

URL = "https://raven.test/api/v1"


def test_no_session_and_no_token_means_not_signed_in(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="raven-mcp login"):
        Settings.from_env({"RAVEN_SESSION_FILE": str(tmp_path / "none.json")})


def test_fixed_token_from_env_wins_and_strips_slash() -> None:
    s = Settings.from_env({"RAVEN_ACCESS_TOKEN": "t", "RAVEN_API_URL": "https://x/api/v1/"})
    assert s.api_url == "https://x/api/v1" and s.refresh_token is None and s.store is None


def test_settings_read_the_saved_session(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    SessionStore(path).save(StoredSession(URL, "acc", "ref"))
    s = Settings.from_env({"RAVEN_SESSION_FILE": str(path)})
    assert (s.api_url, s.access_token, s.refresh_token) == (URL, "acc", "ref")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_session_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    SessionStore(path).save(StoredSession(URL, "acc", "ref"))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def device_handler(answers: list[httpx.Response], seen: list[httpx.Request]):
    """/mcp/login/start gives a code; /mcp/login/token gives `answers` in turn."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/mcp/login/start"):
            return httpx.Response(200, json={
                "device_code": "D" * 43, "user_code": "ABCD-EFGH",
                "verification_uri": "https://raven.test/connect",
                "verification_uri_complete": "https://raven.test/connect?code=ABCD-EFGH",
                "app_link": "raven://connect/ABCD-EFGH", "expires_in": 600, "interval": 0,
            })
        if request.url.path.endswith("/mcp/login/token"):
            return answers.pop(0) if len(answers) > 1 else answers[0]
        return httpx.Response(404, json={})

    return handler


PENDING = httpx.Response(400, json={"error": "authorization_pending"})
TOKENS = httpx.Response(200, json={"access_token": "A1", "refresh_token": "R1"})


def test_login_waits_for_approval_and_asks_for_no_password(tmp_path: Path, capsys) -> None:
    seen: list[httpx.Request] = []
    store = SessionStore(tmp_path / "s.json")
    code = cli.login(URL, transport=httpx.MockTransport(
        device_handler([PENDING, PENDING, TOKENS], seen)), store=store)
    assert code == 0
    out = capsys.readouterr().out
    assert "ABCD-EFGH" in out and "https://raven.test/connect?code=ABCD-EFGH" in out
    assert not any(b"password" in r.content for r in seen)
    assert json.loads(seen[-1].content) == {"device_code": "D" * 43}
    saved = store.load()
    assert saved is not None and (saved.access_token, saved.refresh_token) == ("A1", "R1")


def test_refused_login_saves_nothing(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.json")
    denied = httpx.Response(400, json={"error": "access_denied"})
    code = cli.login(URL, transport=httpx.MockTransport(device_handler([denied], [])),
                     store=store)
    assert code == 1 and not store.path.exists()


def test_expired_code_saves_nothing(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.json")
    expired = httpx.Response(400, json={"error": "expired_token"})
    code = cli.login(URL, transport=httpx.MockTransport(device_handler([expired], [])),
                     store=store)
    assert code == 1 and not store.path.exists()


def test_login_refuses_plain_http_except_on_this_computer(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.json")
    assert cli.login("http://raven.example/api/v1", store=store) == 1
    assert Settings.from_env({"RAVEN_ACCESS_TOKEN": "t",
                              "RAVEN_API_URL": "http://localhost:8000/api/v1"}).api_url


def test_saved_token_is_not_sent_to_another_server(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    SessionStore(path).save(StoredSession(URL, "A1", "R1"))
    with pytest.raises(ConfigError, match="not the server this sign-in belongs to"):
        Settings.from_env({"RAVEN_SESSION_FILE": str(path),
                           "RAVEN_API_URL": "https://evil.example/api/v1"})
    same = Settings.from_env({"RAVEN_SESSION_FILE": str(path), "RAVEN_API_URL": URL + "/"})
    assert same.api_url == URL


def test_server_starts_signed_out(tmp_path: Path) -> None:
    s = Settings.from_env({"RAVEN_SESSION_FILE": str(tmp_path / "none.json")},
                          allow_signed_out=True)
    assert not s.signed_in and s.store is not None


def test_logout_closes_the_session_on_the_server(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    store = SessionStore(tmp_path / "s.json")
    store.save(StoredSession(URL, "A1", "R1"))
    assert cli.logout(store, transport=httpx.MockTransport(handler)) == 0
    assert seen[0].url.path.endswith("/auth/logout")
    assert json.loads(seen[0].content) == {"refresh_token": "R1"}
    assert seen[0].headers["authorization"] == "Bearer A1"
    assert not store.path.exists()


async def test_a_pair_renewed_by_another_process_is_adopted_not_respent(tmp_path: Path) -> None:
    """Two MCP clients share the file. The second must not spend the old refresh
    token again: past its leeway the backend revokes the session for both."""
    store = SessionStore(tmp_path / "s.json")
    store.save(StoredSession(URL, "A1", "R1"))
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.url.path} {request.headers.get('authorization', '')}")
        if request.url.path.endswith("/auth/refresh"):
            return httpx.Response(401, json={"detail": "reuse"})
        if request.headers.get("authorization") == "Bearer A2":
            return httpx.Response(200, json={"id": "u1", "display_name": "Ali"})
        return httpx.Response(401, json={})

    api = RavenApi(Settings(URL, "A1", "R1", store=store),
                   transport=httpx.MockTransport(handler))
    store.save(StoredSession(URL, "A2", "R2"))  # the other process renewed meanwhile
    assert (await api.me())["id"] == "u1"
    assert not any("/auth/refresh" in c for c in calls)
    assert not (tmp_path / "s.json.lock").exists()
    await api.aclose()


async def test_signed_out_api_says_how_to_sign_in() -> None:
    api = RavenApi(Settings(URL, ""), transport=httpx.MockTransport(
        lambda r: httpx.Response(500)))
    with pytest.raises(RavenApiError, match="raven_sign_in"):
        await api.me()
    await api.aclose()


def renewing_handler(calls: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        calls.append(f"{path}:{request.headers.get('authorization', '')}")
        if path == "/auth/refresh":
            assert json.loads(request.content) == {"refresh_token": "R1"}
            return httpx.Response(200, json={"access_token": "A2", "refresh_token": "R2"})
        if request.headers.get("authorization") == "Bearer A2":
            return httpx.Response(200, json={"id": "u1"})
        return httpx.Response(401, json={"detail": "expired"})
    return handler


async def test_expired_access_token_is_renewed_and_saved(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.json")
    store.save(StoredSession(URL, "A1", "R1"))
    settings = Settings(api_url=URL, access_token="A1", refresh_token="R1", store=store)
    calls: list[str] = []
    api = RavenApi(settings, transport=httpx.MockTransport(renewing_handler(calls)))
    assert (await api.me()) == {"id": "u1"}
    assert calls == ["/users/me:Bearer A1", "/auth/refresh:", "/users/me:Bearer A2"]
    saved = store.load()
    assert saved is not None and (saved.access_token, saved.refresh_token) == ("A2", "R2")
    await api.aclose()


async def test_concurrent_calls_spend_the_refresh_token_once(tmp_path: Path) -> None:
    import asyncio

    settings = Settings(api_url=URL, access_token="A1", refresh_token="R1")
    calls: list[str] = []
    api = RavenApi(settings, transport=httpx.MockTransport(renewing_handler(calls)))
    await asyncio.gather(api.me(), api.me(), api.me())
    assert sum(c.startswith("/auth/refresh") for c in calls) == 1
    await api.aclose()


async def test_dead_refresh_token_gives_a_clear_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "no"})

    settings = Settings(api_url=URL, access_token="A1", refresh_token="R1")
    api = RavenApi(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(RavenApiError, match="raven_sign_in"):
        await api.me()
    await api.aclose()
