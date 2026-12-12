"""`raven-mcp serve-http`: the same tools over HTTP, for one hosted address.

Many users share this process. Nobody signs in here: each request carries its
own user's Raven access token (`Authorization: Bearer ...`), which the
assistant obtained through OAuth and renews itself. The token is checked against
the Raven API, used for that one request, and never written down or logged.

The endpoint is stateless and answers in plain JSON, so any reverse proxy that
forwards a POST body can sit in front of it, and any number of copies can run.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from raven_mcp.api import CONNECTION_EXPIRED, RavenApi, RavenApiError, new_client
from raven_mcp.config import DEFAULT_API_URL, ConfigError, Settings, check_api_url
from raven_mcp.server import Hosted, build_server

MCP_PATH = "/mcp"
SCOPE = "mcp"
DEFAULT_RESOURCE_URL = "https://raven.uz/mcp"
DEFAULT_ISSUER_URL = "https://raven.uz"
DEFAULT_INTERNAL_API_HOSTS = "api"

# How long an answer from /users/me is trusted. A token revoked in Raven keeps
# passing this gate for at most VALID_SECONDS; the API itself still refuses it.
VALID_SECONDS = 60.0
# Short, so a token that starts working is not locked out, yet a client
# repeating a bad token does not become one API call per request.
INVALID_SECONDS = 5.0
MAX_CACHED = 10_000


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass(frozen=True)
class HttpSettings:
    api_url: str
    resource_url: str
    issuer_url: str
    allowed_hosts: list[str] = field(default_factory=list)
    allowed_origins: list[str] = field(default_factory=list)
    timeout_seconds: float = 15.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> HttpSettings:
        env = dict(os.environ if env is None else env)
        resource_url = env.get("RAVEN_MCP_RESOURCE_URL", "").strip() or DEFAULT_RESOURCE_URL
        issuer_url = env.get("RAVEN_MCP_ISSUER_URL", "").strip() or DEFAULT_ISSUER_URL
        for name, url in (("RAVEN_MCP_RESOURCE_URL", resource_url),
                          ("RAVEN_MCP_ISSUER_URL", issuer_url)):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ConfigError(f"{name} must be a full http(s) address, not {url!r}.")

        # The proxy passes the public Host header on, or replaces it with the
        # name it reaches this container by. Both must be accepted, or the
        # SDK's DNS-rebinding check answers 421. "name:*" means any port.
        hosts = _split(env.get("RAVEN_MCP_ALLOWED_HOSTS", ""))
        if not hosts:
            public = urlsplit(resource_url).netloc
            hosts = [public, "localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "mcp", "mcp:*"]
        # The same check refuses any request whose Origin header is not listed
        # (requests without one pass). Only a browser sends Origin.
        origins = _split(env.get("RAVEN_MCP_ALLOWED_ORIGINS", ""))
        if not origins:
            origins = sorted({_origin(resource_url), _origin(issuer_url)})
        # Hosts the API may be reached at over plain http: container names on
        # the private network this process shares with it. Set it empty to allow none.
        listed = env.get("RAVEN_MCP_INTERNAL_API_HOSTS", DEFAULT_INTERNAL_API_HOSTS)
        internal = tuple(h.lower() for h in _split(listed))
        return cls(
            api_url=check_api_url(
                env.get("RAVEN_API_URL", "").strip() or DEFAULT_API_URL, internal_hosts=internal
            ),
            resource_url=resource_url,
            issuer_url=issuer_url,
            allowed_hosts=hosts,
            allowed_origins=origins,
            timeout_seconds=float(env.get("RAVEN_TIMEOUT_SECONDS", "15")),
        )


class RavenUnavailable(RuntimeError):
    """The token could not be checked because the Raven API did not answer."""


class RavenTokenVerifier:
    """Accepts a bearer token when the Raven API accepts it at GET /users/me.

    Answers are remembered under the SHA-256 of the token, so the token itself
    is never kept beyond the request that carried it.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        # digest -> (monotonic time it stops being trusted, the user's id or None if refused)
        self._cache: dict[str, tuple[float, str | None]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and now < cached[0]:
            return self._granted(token, cached[1])

        try:
            resp = await self._client.get(
                "/users/me", headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            # Not the caller's fault. Answering "invalid token" would make the
            # assistant discard a good connection, so this fails as a server error.
            raise RavenUnavailable(f"Raven API unreachable: {exc.__class__.__name__}") from None
        if resp.status_code in (401, 403):
            self._remember(key, now + INVALID_SECONDS, None)
            return None
        if resp.status_code != 200:
            raise RavenUnavailable(f"Raven API answered {resp.status_code} to the token check")
        try:
            user_id = str(resp.json().get("id") or "")
        except (ValueError, AttributeError):
            raise RavenUnavailable("Raven API answered the token check with no JSON") from None
        self._remember(key, now + VALID_SECONDS, user_id)
        return self._granted(token, user_id)

    def _granted(self, token: str, user_id: str | None) -> AccessToken | None:
        if user_id is None:
            return None
        # /users/me does not list scopes. A token Raven accepts there is taken
        # to carry the one scope this server asks for.
        return AccessToken(token=token, client_id="raven-mcp", scopes=[SCOPE], subject=user_id)

    def _remember(self, key: str, until: float, user_id: str | None) -> None:
        if len(self._cache) >= MAX_CACHED:
            # Bounded, so a stream of made-up tokens cannot grow it without end.
            now = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            if len(self._cache) >= MAX_CACHED:
                self._cache.clear()
        self._cache[key] = (until, user_id)


class PostOnly:
    """Answers 405 to anything but POST on the MCP path.

    A GET there asks for a server-to-client event stream. A stateless server
    has nothing to send on one, and the SDK would hold it open until the proxy
    cut it. 405 is what the protocol specifies for a server without that stream.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["path"].rstrip("/") == MCP_PATH
            and scope["method"] != "POST"
        ):
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_http_app(
    settings: HttpSettings, transport: httpx.AsyncBaseTransport | None = None
) -> Starlette:
    """The ASGI app. `transport` replaces the network in tests."""
    api_settings = Settings(
        api_url=settings.api_url, access_token="", timeout_seconds=settings.timeout_seconds
    )
    # One connection pool for every user. It carries no account: the token goes
    # on each request. Cookies are refused outright, because a cookie set by
    # one user's response would otherwise be sent with the next user's request.
    client = new_client(api_settings, transport)
    client.cookies.jar.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))

    def api_for_this_request() -> RavenApi:
        # The SDK keeps the verified token in a context variable that belongs
        # to the request being handled, so concurrent requests each read their own.
        access = get_access_token()
        if access is None:  # cannot happen behind the auth middleware; refuse anyway
            raise RavenApiError(401, CONNECTION_EXPIRED)
        return RavenApi(
            Settings(
                api_url=settings.api_url,
                access_token=access.token,
                timeout_seconds=settings.timeout_seconds,
                hosted=True,
            ),
            client=client,
        )

    server = build_server(
        api_for_this_request,
        hosted=Hosted(
            auth=AuthSettings(
                issuer_url=settings.issuer_url,
                resource_server_url=settings.resource_url,
                required_scopes=[SCOPE],
                # Raven's /users/me does not say which resource a token was
                # issued for, so there is nothing to compare.
                validate_token_resource=False,
            ),
            token_verifier=RavenTokenVerifier(client),
            close=client.aclose,
        ),
    )

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> Response:
        """For the container health check: no token, and no call to Raven."""
        return PlainTextResponse("ok")

    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=settings.allowed_origins,
        ),
    )
    app.add_middleware(PostOnly)
    return app


def serve_http(host: str, port: int) -> int:
    import uvicorn  # comes with the mcp package; not needed for stdio

    app = build_http_app(HttpSettings.from_env())
    # uvicorn's access log has the request line and status only: no headers, so no tokens.
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0
