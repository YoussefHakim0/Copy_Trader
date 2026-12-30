"""Protection around every request: security headers, size limits and safe error messages."""

from __future__ import annotations

import logging

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024
MAX_URL_BYTES = 2048

SECURITY_HEADERS = {
    # Only load scripts, styles etc. from our own address, and never show us inside a frame
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
        "form-action 'self'; object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
HSTS = "max-age=31536000; includeSubDomains"  # "always use HTTPS", for one year


async def _read_body(scope: Scope, receive: Receive) -> bytes | None:
    """Read the whole body, or return None as soon as it is too large."""
    for name, value in scope["headers"]:
        if name == b"content-length" and value.isdigit() and int(value) > MAX_BODY_BYTES:
            return None
    # Also count what really arrives: the announced size can be missing or wrong
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":  # the browser went away
            return bytes(body)
        body += message.get("body", b"")
        if len(body) > MAX_BODY_BYTES:
            return None
        if not message.get("more_body", False):
            return bytes(body)


class ProtectionMiddleware:
    """Must be the outermost middleware, so nothing can answer without these protections."""

    def __init__(self, app: ASGIApp, *, hsts: bool) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False
        path: str = scope["path"]

        async def protected_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                if self.hsts:
                    headers["Strict-Transport-Security"] = HSTS
                if path == "/auth" or path.startswith("/auth/"):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        async def refuse(status: int, detail: str) -> None:
            await JSONResponse({"detail": detail}, status)(scope, receive, protected_send)

        if len(scope.get("raw_path") or path) + len(scope["query_string"]) > MAX_URL_BYTES:
            await refuse(414, "address too long")
            return
        body = await _read_body(scope, receive)
        if body is None:
            await refuse(413, "request too large")
            return

        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        try:
            await self.app(scope, replay, protected_send)
        except Exception:
            # The details go only to the log, which masks secrets
            logger.exception("Unhandled error")
            if started:
                raise  # too late for a clean answer: let the server cut the connection
            await refuse(500, "internal error")
