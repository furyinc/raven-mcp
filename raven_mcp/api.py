"""A thin async client for the Raven REST API (/api/v1).

The MCP server talks to Raven only through this client, as the signed-in user.
It never touches the database: every permission, suspension and deletion-window
rule the API enforces applies to the assistant exactly as it applies to the apps.

Only the endpoints listed below are reachable. That list is the policy: the
timer, focus sessions, rooms, streams, DMs, privacy settings and anything that
deletes are not here on purpose (see README, "What the assistant may and may not do").
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from raven_mcp import __version__
from raven_mcp.config import Settings, StoredSession

USER_AGENT = f"raven-mcp/{__version__}"
NOT_SIGNED_IN = (
    "Not signed in to Raven. Call raven_sign_in: it gives a link and a code to approve "
    "in the Raven app."
)
# Over HTTP the assistant holds the sign-in (OAuth) and renews it itself, so
# there is no tool to call: the person reconnects in the assistant.
CONNECTION_EXPIRED = (
    "The connection to Raven has expired. Tell the user to reconnect Raven in their "
    "assistant, then try again."
)


def new_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.api_url,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        timeout=settings.timeout_seconds,
        transport=transport,
    )


class RavenApiError(RuntimeError):
    """A request to the Raven API failed; the message is safe to show to the model."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class RavenApi:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        """`client`: a connection pool owned by the caller. The HTTP server passes
        one pool to a new RavenApi per request; the token is sent with each
        request and is never kept on the client, so sharing the pool shares no
        account."""
        self._settings = settings
        self._access = settings.access_token
        self._refresh = settings.refresh_token
        self._refresh_lock = asyncio.Lock()
        self._pending: dict[str, Any] | None = None  # a sign-in waiting for approval
        self._owns_client = client is None
        self._client = client or new_client(settings, transport)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ── Transport ────────────────────────────────────────────────────────────

    async def _renew(self, stale_access: str) -> bool:
        """Spend the refresh token once for a new pair. Refresh tokens are single-use,
        so concurrent callers share one renewal."""
        async with self._refresh_lock:
            if self._access != stale_access:  # someone renewed while we waited
                return True
            store = self._settings.store
            if store is not None:
                # The wait for another process is blocking file work.
                await asyncio.to_thread(store.acquire)
            try:
                if store is not None:
                    # Another process sharing the session file may have renewed
                    # already. Its pair is the live one; spending ours again
                    # would make the backend revoke the session for both.
                    saved = store.load()
                    if saved is not None and saved.access_token not in (stale_access, ""):
                        self._access = saved.access_token
                        self._refresh = saved.refresh_token
                        return True
                if not self._refresh:
                    return False
                try:
                    resp = await self._client.post(
                        "/auth/refresh", json={"refresh_token": self._refresh}
                    )
                except httpx.HTTPError:
                    return False
                if resp.status_code != 200:
                    return False
                body = resp.json()
                self._adopt(body["access_token"], body.get("refresh_token", self._refresh))
                return True
            finally:
                if store is not None:
                    store.release()

    def _adopt(self, access: str, refresh: str | None) -> None:
        self._access = access
        self._refresh = refresh
        if self._settings.store is not None:
            self._settings.store.save(StoredSession(self._settings.api_url, access, refresh))

    # ── Sign-in: approved in the Raven app, never a password here ────────────

    @property
    def signed_in(self) -> bool:
        return bool(self._access)

    @property
    def sign_in_seconds_left(self) -> int:
        """Seconds the code on screen is still valid; 0 when none is waiting."""
        if self._pending is None:
            return 0
        return max(0, int(self._pending["deadline"] - asyncio.get_running_loop().time()))

    async def begin_sign_in(self, client_name: str) -> dict[str, Any]:
        """Ask Raven for a code the user approves in the app (RFC 8628 shape).
        A request still waiting is reused, so the code on screen stays valid."""
        now = asyncio.get_running_loop().time()
        if self._pending is not None and now < self._pending["deadline"]:
            return self._pending
        try:
            resp = await self._client.post("/mcp/login/start", json={"client_name": client_name})
        except httpx.HTTPError as exc:
            raise RavenApiError(0, f"Could not reach the Raven API: {exc.__class__.__name__}") from exc
        if resp.status_code == 404:
            raise RavenApiError(404, "This Raven server does not offer the assistant connector.")
        if resp.status_code >= 400:
            raise RavenApiError(resp.status_code, f"Raven refused the sign-in: {_detail(resp)}")
        body = resp.json()
        body["deadline"] = now + float(body.get("expires_in", 600))
        self._pending = body
        return body

    async def poll_sign_in(self, wait_seconds: float) -> str:
        """Wait up to `wait_seconds` for the approval.
        Returns "approved", "pending", "denied" or "expired"."""
        pending = self._pending
        if pending is None:
            return "expired"
        loop = asyncio.get_running_loop()
        interval = max(1.0, float(pending.get("interval", 3)))
        until = loop.time() + max(0.0, wait_seconds)
        while True:
            try:
                resp = await self._client.post(
                    "/mcp/login/token", json={"device_code": pending["device_code"]}
                )
            except httpx.HTTPError as exc:
                raise RavenApiError(
                    0, f"Could not reach the Raven API: {exc.__class__.__name__}"
                ) from exc
            if resp.status_code == 200:
                body = resp.json()
                self._adopt(body["access_token"], body.get("refresh_token"))
                self._pending = None
                return "approved"
            error = _error_code(resp)
            if error == "access_denied":
                self._pending = None
                return "denied"
            if error != "authorization_pending" or loop.time() >= pending["deadline"]:
                self._pending = None
                return "expired"
            if loop.time() + interval > until:
                return "pending"
            await asyncio.sleep(interval)

    async def sign_out(self) -> None:
        """Close the session on the server, then forget it here."""
        refresh, access = self._refresh, self._access
        self._access, self._refresh, self._pending = "", None, None
        if self._settings.store is not None:
            self._settings.store.clear()
        if not (refresh or access):
            return
        try:
            await self._client.post(
                "/auth/logout",
                json={"refresh_token": refresh} if refresh else None,
                headers={"Authorization": f"Bearer {access}"} if access else None,
            )
        except httpx.HTTPError:
            pass  # forgotten here either way; it can be closed from the app

    async def _send(
        self, method: str, path: str, params: dict[str, Any], json: dict[str, Any] | None
    ) -> httpx.Response:
        return await self._client.request(
            method, path, params=params, json=json,
            headers={"Authorization": f"Bearer {self._access}"},
        )

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        if not self._access:
            raise RavenApiError(401, CONNECTION_EXPIRED if self._settings.hosted else NOT_SIGNED_IN)
        used = self._access
        try:
            resp = await self._send(method, path, clean, json)
            if resp.status_code == 401 and await self._renew(used):
                resp = await self._send(method, path, clean, json)
        except httpx.HTTPError as exc:
            raise RavenApiError(0, f"Could not reach the Raven API: {exc.__class__.__name__}") from exc
        if resp.status_code == 401 and self._settings.hosted:
            raise RavenApiError(401, CONNECTION_EXPIRED)
        if resp.status_code == 401:
            raise RavenApiError(
                401, "Raven no longer accepts the saved sign-in. Call raven_sign_in to sign in again."
            )
        if resp.status_code == 403:
            raise RavenApiError(403, f"Raven refused this request: {_detail(resp)}")
        if resp.status_code == 404:
            raise RavenApiError(404, "Not found in Raven.")
        if resp.status_code == 422:
            raise RavenApiError(422, f"Raven rejected the input: {_detail(resp)}")
        if resp.status_code >= 400:
            raise RavenApiError(resp.status_code, f"Raven API error {resp.status_code}: {_detail(resp)}")
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    # ── Profile (read only) ──────────────────────────────────────────────────

    async def me(self) -> dict[str, Any]:
        return await self._request("GET", "/users/me")

    # ── Tasks ────────────────────────────────────────────────────────────────

    async def tasks(
        self,
        project_id: str | None = None,
        status: str | None = None,
        due_today: bool = False,
    ) -> list[dict[str, Any]]:
        return await self._request(
            "GET", "/tasks/",
            {"project_id": project_id, "status": status, "due_today": "true" if due_today else None},
        )

    async def task(self, task_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/tasks/{task_id}")

    async def create_task(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/tasks/", json=body)

    async def update_task(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PATCH", f"/tasks/{task_id}", json=body)

    # ── Projects (called "chapters" in the apps) ─────────────────────────────

    async def projects(self, status: str | None = None) -> list[dict[str, Any]]:
        return await self._request("GET", "/projects/", {"status": status})

    async def project(self, project_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/projects/{project_id}")

    async def create_project(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/projects/", json=body)

    async def update_project(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PATCH", f"/projects/{project_id}", json=body)

    # ── Task offers: proposing a new task to a friend, who accepts or declines ─
    # Contract as the desktop app calls it (backend: task_offers). Not an assignment:
    # nothing lands in the friend's plan unless they accept it into one of their projects.

    async def task_recipients(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/task-offers/recipients")

    async def offer_task(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/task-offers", json=body)

    async def task_offers(self, direction: str) -> list[dict[str, Any]]:
        return await self._request("GET", f"/task-offers/{direction}")

    async def accept_task_offer(self, offer_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", f"/task-offers/{offer_id}/accept", json=body)

    async def decline_task_offer(self, offer_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/task-offers/{offer_id}/decline")


def _error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        err = body.get("error") or (
            body.get("detail", {}).get("error") if isinstance(body.get("detail"), dict) else ""
        )
        return str(err or "")
    return ""


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])[:300]
    return str(body)[:300]
