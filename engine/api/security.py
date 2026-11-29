"""Local-only request validation for P.E.K.K.A's desktop-control API."""

from __future__ import annotations

import hmac
import ipaddress
import os
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send


CONTROL_TOKEN_ENV = "PEKKA_CONTROL_TOKEN"
MIN_CONTROL_TOKEN_LENGTH = 32
ALLOWED_ORIGINS = frozenset({
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
})


def load_control_token(environ: dict[str, str] | None = None) -> str | None:
    """Read a launcher-provided token without retaining invalid values."""
    source = os.environ if environ is None else environ
    value = source.get(CONTROL_TOKEN_ENV, "")
    if not isinstance(value, str) or len(value) < MIN_CONTROL_TOKEN_LENGTH or any(char.isspace() for char in value):
        return None
    return value


def is_loopback_bind_host(host: str) -> bool:
    """Only permit Uvicorn to bind a loopback address or localhost."""
    candidate = (host or "").strip().lower()
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _is_loopback_address(address: str | None) -> bool:
    if not address:
        return False
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def is_loopback_host(host: str | None) -> bool:
    """Validate the request Host header without resolving arbitrary names."""
    value = (host or "").strip().lower()
    if not value or any(char in value for char in "@/,\\ "):
        return False
    try:
        parsed = urlsplit(f"//{value}")
        hostname = parsed.hostname
        # Accessing .port validates malformed ports such as ``localhost:bad``.
        _ = parsed.port
    except ValueError:
        return False
    return hostname == "localhost" or _is_loopback_address(hostname)


def _is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def _bearer_token(value: str | None) -> str | None:
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token or any(char.isspace() for char in token):
        return None
    return token


def _tokens_match(presented: str, expected: str) -> bool:
    """Compare arbitrary header text without exposing a token through timing."""
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


class LocalControlMiddleware:
    """Require a launcher token before any API handler can inspect a request."""

    def __init__(self, app: ASGIApp, *, control_token: str | None) -> None:
        self.app = app
        self.control_token = control_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        client = scope.get("client")
        peer = client[0] if client else None
        if not _is_loopback_address(peer):
            await self._reject(send, 403, "Local requests only.")
            return
        if not is_loopback_host(headers.get("host")):
            await self._reject(send, 403, "Loopback Host header required.")
            return
        origin = headers.get("origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            await self._reject(send, 403, "Origin is not allowed.")
            return

        path = scope["path"]
        # CORS preflight cannot carry Authorization. It cannot run an endpoint,
        # and remains limited to loopback peers, hosts, and known origins above.
        if _is_api_path(path) and scope["method"] != "OPTIONS":
            if self.control_token is None:
                await self._reject(send, 503, "API control token is not configured.", origin=origin)
                return
            presented = _bearer_token(headers.get("authorization"))
            if presented is None or not _tokens_match(presented, self.control_token):
                await self._reject(send, 401, "Valid bearer token required.", origin=origin)
                return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send: Send, status: int, detail: str, *, origin: str | None = None) -> None:
        body = ('{"detail":"' + detail + '"}').encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        # This middleware is outside CORS. After peer, Host and Origin checks,
        # allow the trusted frontend to read auth failures without granting access.
        if origin in ALLOWED_ORIGINS:
            headers.extend([(b"access-control-allow-origin", origin.encode("ascii")), (b"vary", b"Origin")])
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        })
        await send({"type": "http.response.body", "body": body})
