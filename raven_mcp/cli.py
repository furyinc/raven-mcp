"""`raven-mcp login | status | logout`: sign-in from a terminal.

No password is typed here. `login` asks Raven for a short code, shows a link, and
waits while the user approves the request in the Raven app. Only the resulting
token pair is kept, and it can reach the assistant's tools and nothing else.
The same sign-in is available from inside the assistant as raven_sign_in.
"""

from __future__ import annotations

import asyncio
import platform
import sys

import httpx

from raven_mcp.api import RavenApi, RavenApiError
from raven_mcp.config import (
    DEFAULT_API_URL,
    ConfigError,
    SessionStore,
    Settings,
    check_api_url,
    default_session_path,
)


def client_name() -> str:
    """What the approval screen and the session list call this connection."""
    host = platform.node() or "this computer"
    return f"Assistant on {host}"[:120]


def login(
    api_url: str,
    transport: httpx.AsyncBaseTransport | None = None,
    store: SessionStore | None = None,
    wait_seconds: float = 600,
) -> int:
    try:
        api_url = check_api_url(api_url)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    store = store or SessionStore(default_session_path())
    settings = Settings(api_url=api_url, access_token="", store=store)

    async def run() -> int:
        api = RavenApi(settings, transport=transport)
        try:
            pending = await api.begin_sign_in(client_name())
            print("To connect this assistant to Raven, approve the request in the Raven app.")
            print(f"  Link: {pending['verification_uri_complete']}")
            print(f"  Code: {pending['user_code']}")
            print("Waiting for approval.")
            outcome = await api.poll_sign_in(wait_seconds)
        except RavenApiError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        finally:
            await api.aclose()
        if outcome == "approved":
            print(f"Signed in. Session saved to {store.path}")
            return 0
        print(
            {
                "denied": "The request was refused in the Raven app.",
                "expired": "The code expired before it was approved. Run `raven-mcp login` again.",
                "pending": "The request was not approved in time. Run `raven-mcp login` again.",
            }[outcome],
            file=sys.stderr,
        )
        return 1

    return asyncio.run(run())


def status(store: SessionStore | None = None, transport: httpx.BaseTransport | None = None) -> int:
    store = store or SessionStore(default_session_path())
    saved = store.load()
    if saved is None:
        print("Not signed in. Run `raven-mcp login`.")
        return 1
    try:
        with httpx.Client(base_url=saved.api_url, timeout=20, transport=transport,
                          headers={"Authorization": f"Bearer {saved.access_token}"}) as client:
            resp = client.get("/users/me")
    except httpx.HTTPError as exc:
        print(f"Could not reach Raven: {exc.__class__.__name__}")
        return 1
    if resp.status_code == 200:
        me = resp.json()
        print(f"Signed in as @{me.get('username') or me.get('display_name')} at {saved.api_url}")
        return 0
    print(f"Saved session is not accepted ({resp.status_code}); it renews on first use, "
          "or run `raven-mcp login` again.")
    return 1


def logout(
    store: SessionStore | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    """Close the session on the server and remove it here."""
    store = store or SessionStore(default_session_path())
    saved = store.load()
    if saved is None:
        print("Not signed in.")
        return 0

    async def run() -> None:
        api = RavenApi(
            Settings(saved.api_url, saved.access_token, saved.refresh_token, store=store),
            transport=transport,
        )
        try:
            await api.sign_out()
        finally:
            await api.aclose()

    asyncio.run(run())
    print("Signed out. The session was closed on Raven and removed from this computer.")
    return 0


def default_api_url() -> str:
    return DEFAULT_API_URL
