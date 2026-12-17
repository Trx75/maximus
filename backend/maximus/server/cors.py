"""Cross-origin policy for the loopback IPC surface (ADR-014).

The backend binds 127.0.0.1, but the UI never shares its origin: in development the page
is served by Vite on http://127.0.0.1:5180, in a packaged build by Tauri's custom
protocol, while the backend sits on an ephemeral port. The ticket exchange is a ``fetch``
carrying an ``Authorization`` header, so a browser sends a preflight and then refuses to
read the response unless we answer with an explicit allowlist.

Policy:

* exact origins only, never a wildcard. The packaged Tauri origins are the only built-in
  entry; a dev origin has to be requested by the launcher that started the backend;
* only the HTTP routes the UI fetches are decorated — the session exchange, the status line and
  the attachment upload. The WebSocket is not: browsers do
  not apply CORS to it, and it is gated by a single-use ticket obtainable only through the
  decorated ``/api/session``;
* no cookies and no credentials. The bearer token is the whole authenticator and is still
  required — CORS decides who may *read* a response, not who may connect.

A request with no ``Origin`` header is a native client (the Tauri shell, the test suite,
scripts/smoke.mjs) and is left alone. An ``Origin`` we did not admit is refused outright
rather than answered-and-unreadable: a browser would report an opaque "Failed to fetch",
where a 403 names the origin and the flag that admits it.

Because a page cannot forge its own origin, this allowlist is also what defeats DNS
rebinding: a hostile site that resolves its own hostname to 127.0.0.1 still presents its
own origin and is refused.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("maximus.server.cors")

#: The only routes a browser is ever allowed to fetch. Everything else stays native.
#: `/api/attachments` joined the list with ADR-066, and not by accident: the upload is a
#: cross-origin POST carrying both an `Authorization` header and a JSON body, so the browser
#: preflights it, and a path left out here answers that preflight with a 405 and no allow-origin —
#: which reaches the page as "Failed to fetch" and an attachment that never arrived. Measured in the
#: real window on 2026-10-20; the unit tests cannot see it, because a TestClient sends no Origin and
#: no preflight.
CORS_PATHS: Final[frozenset[str]] = frozenset(
    {"/api/session", "/api/status", "/api/attachments"}
)

#: The machine-readable marker in a refusal body; the UI keys off it.
ORIGIN_NOT_ALLOWED: Final = "origin_not_allowed"

_ALLOW_ORIGIN: Final = b"access-control-allow-origin"
_VARY: Final = (b"vary", b"Origin")
_ALLOWED_METHODS: Final = b"GET, POST, OPTIONS"
_ALLOWED_HEADERS: Final = b"Authorization, Content-Type"
#: How long a browser may reuse a preflight. The token is per-launch, so a short window
#: is enough to keep reconnects quiet without caching the decision across restarts.
_PREFLIGHT_MAX_AGE_S: Final = 300


def _header(scope: Scope, name: bytes) -> str | None:
    headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
    for key, value in headers:  # ASGI header keys are already lowercased bytes
        if key == name:
            return value.decode("latin-1")
    return None


class LoopbackCORSMiddleware:
    """Answer preflights and decorate responses for origins on an exact allowlist."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_origins: Iterable[str] = (),
        paths: frozenset[str] = CORS_PATHS,
    ) -> None:
        self._app = app
        self._origins = frozenset(allowed_origins)
        self._paths = frozenset(paths)

    @property
    def allowed_origins(self) -> frozenset[str]:
        return self._origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in self._paths:
            await self._app(scope, receive, send)
            return

        origin = _header(scope, b"origin")
        if origin is None:
            # Native client: CORS does not apply and nothing is added to the response.
            await self._app(scope, receive, send)
            return

        if origin not in self._origins:
            log.warning(
                "refusing cross-origin %s to %s from %s (allowed: %s)",
                scope["method"],
                scope["path"],
                origin,
                ", ".join(sorted(self._origins)) or "none",
            )
            await _refuse(send, origin)
            return

        if scope["method"] == "OPTIONS" and _header(scope, b"access-control-request-method"):
            await _preflight(send, origin)
            return

        allow = (_ALLOW_ORIGIN, origin.encode("latin-1"))

        async def decorated(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), allow, _VARY]}
            await send(message)

        await self._app(scope, receive, decorated)


async def _preflight(send: Send, origin: str) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 204,
            "headers": [
                (_ALLOW_ORIGIN, origin.encode("latin-1")),
                (b"access-control-allow-methods", _ALLOWED_METHODS),
                (b"access-control-allow-headers", _ALLOWED_HEADERS),
                (b"access-control-max-age", str(_PREFLIGHT_MAX_AGE_S).encode()),
                _VARY,
            ],
        }
    )
    await send({"type": "http.response.body", "body": b""})


async def _refuse(send: Send, origin: str) -> None:
    body = json.dumps(
        {
            "error": ORIGIN_NOT_ALLOWED,
            "origin": origin,
            "hint": f"start the backend with --allow-origin {origin}",
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                _VARY,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
