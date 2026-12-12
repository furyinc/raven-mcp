"""Settings and the stored sign-in.

`raven-mcp login` asks for an email and password once, in the user's own terminal,
and keeps only the resulting token pair in a per-user file. The password is never
stored. The server renews the pair itself, so nothing secret goes in the MCP
client's config.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_API_URL = "https://api.raven.uz/api/v1"


class ConfigError(RuntimeError):
    """The server cannot start: not signed in, or pointed at an address it must not use."""


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def check_api_url(url: str, internal_hosts: tuple[str, ...] = ()) -> str:
    """The address the sign-in and every request go to.

    HTTPS only, because a bearer token travels with each request. Plain HTTP is
    accepted for this computer alone, for development against a local backend.

    `internal_hosts` is for the hosted HTTP server only: it reaches the API by a
    container name on a private network, where there is no TLS to speak. Those
    names are listed by the operator; stdio never passes any.
    """
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return url
    if parts.scheme == "http" and (host in _LOCAL_HOSTS or host in internal_hosts):
        return url
    raise ConfigError(
        f"Refusing the Raven address {url!r}: it must start with https:// "
        "(http:// is accepted for localhost only)."
    )


def same_origin(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme, pa.hostname, pa.port) == (pb.scheme, pb.hostname, pb.port)


def default_session_path(env: dict[str, str] | None = None) -> Path:
    env = dict(os.environ if env is None else env)
    if env.get("RAVEN_SESSION_FILE"):
        return Path(env["RAVEN_SESSION_FILE"])
    if sys.platform == "win32" and env.get("APPDATA"):
        return Path(env["APPDATA"]) / "raven-mcp" / "session.json"
    base = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "raven-mcp" / "session.json"


@dataclass
class StoredSession:
    api_url: str
    access_token: str
    refresh_token: str | None = None


class SessionStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> StoredSession | None:
        try:
            data: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
            return StoredSession(
                api_url=str(data["api_url"]),
                access_token=str(data["access_token"]),
                refresh_token=data.get("refresh_token"),
            )
        except (OSError, ValueError, KeyError):
            return None

    def save(self, session: StoredSession) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        payload = json.dumps(session.__dict__, indent=2)
        # Create the file owner-only before the token goes into it.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def acquire(self, wait_seconds: float = 20.0) -> None:
        """Take the renewal lock: one process at a time renews the pair.

        Refresh tokens are single-use and the backend revokes the whole session
        when a superseded one comes back after its short leeway. Two MCP clients
        (Claude Desktop and Claude Code, say) share this file, so the second to
        notice an expired token waits for the first and then reads what it
        saved, and does not spend the old token again. A lock file works the
        same on Windows, macOS and Linux; one left by a process that died is
        taken over after `wait_seconds`.
        """
        lock = self._lock_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                os.close(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    return  # stale: the holder is gone
                time.sleep(0.05)

    def release(self) -> None:
        self._lock_path.unlink(missing_ok=True)

    @property
    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")


@dataclass(frozen=True)
class Settings:
    api_url: str
    access_token: str
    refresh_token: str | None = None
    store: SessionStore | None = None
    timeout_seconds: float = 15.0
    # Served over HTTP: the token is the caller's OAuth token, renewed by their
    # assistant. Nothing is saved or renewed here.
    hosted: bool = False

    @property
    def signed_in(self) -> bool:
        return bool(self.access_token)

    @classmethod
    def from_env(
        cls, env: dict[str, str] | None = None, *, allow_signed_out: bool = False
    ) -> Settings:
        """`allow_signed_out`: the server starts without a session, so the user
        can sign in from the assistant with raven_sign_in."""
        env = dict(os.environ if env is None else env)
        timeout = float(env.get("RAVEN_TIMEOUT_SECONDS", "15"))
        token = env.get("RAVEN_ACCESS_TOKEN", "").strip()
        if token:  # a fixed token: no renewal, for tests and one-off use
            url = check_api_url(env.get("RAVEN_API_URL", DEFAULT_API_URL))
            return cls(api_url=url, access_token=token, timeout_seconds=timeout)
        store = SessionStore(default_session_path(env))
        saved = store.load()
        if saved is None and allow_signed_out:
            url = check_api_url(env.get("RAVEN_API_URL", DEFAULT_API_URL))
            return cls(api_url=url, access_token="", store=store, timeout_seconds=timeout)
        if saved is None:
            raise ConfigError(
                "Not signed in to Raven. Run `raven-mcp login` and approve the request in "
                "the Raven app."
            )
        url = check_api_url(saved.api_url)
        override = env.get("RAVEN_API_URL", "").strip()
        if override and not same_origin(check_api_url(override), url):
            # The saved token belongs to the server it was issued by. Sending it
            # anywhere else would hand that server the user's account.
            raise ConfigError(
                f"RAVEN_API_URL ({override}) is not the server this sign-in belongs to "
                f"({url}). Run `raven-mcp login --api-url {override}` to sign in there."
            )
        return cls(
            api_url=url,
            access_token=saved.access_token,
            refresh_token=saved.refresh_token,
            store=store,
            timeout_seconds=timeout,
        )
