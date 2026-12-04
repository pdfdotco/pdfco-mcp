"""One JSON line per HTTP request and per tool call, and nothing sensitive in either.

HTTP line: request id, client IP (as the load balancer saw it), method, path
without the query, status, duration. Tool line: the same request id, tool name,
user id, duration, outcome.
Tokens, API keys, file URLs, tool arguments and query strings are never logged;
query strings carry OAuth codes and state (`/auth/callback?code=...`), which is
also why uvicorn's own access log is turned off in hosted mode.
"""

import json
import logging
import time
import uuid
from contextvars import ContextVar

from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Each line is a complete JSON document, so CloudWatch Logs Insights reads its
# fields without parsing.
events = logging.getLogger("pdfco.mcp.hosted.events")

_request_id: ContextVar[str | None] = ContextVar("pdfco_request_id", default=None)


def emit(event: str, **fields) -> None:
    events.info(json.dumps({"event": event, **fields}, separators=(",", ":")))


def configure_logging() -> None:
    """Logging for `pdfco-mcp hosted`: events as bare JSON, the rest at INFO."""
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    events.addHandler(handler)
    events.setLevel(logging.INFO)
    events.propagate = False
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    # httpx logs every request URL at INFO; keep it quiet whatever the level.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return None


def _client_ip(scope: Scope) -> str | None:
    """The address the load balancer saw: the last X-Forwarded-For entry.

    The ALB, in its default append mode, adds the address of its peer at the
    end; entries before it come from the client and can be anything. This
    assumes one trusted proxy (the ALB) with client port preservation off.
    """
    forwarded = _header(scope, b"x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    client = scope.get("client")
    return client[0] if client else None


class RequestLogMiddleware:
    """Pure ASGI, outermost, so it times and sees every response."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = _header(scope, b"x-amzn-trace-id") or uuid.uuid4().hex
        token = _request_id.set(request_id)
        started = time.monotonic()
        status = 500

        async def recording_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, recording_send)
        finally:
            emit(
                "http",
                request_id=request_id,
                client_ip=_client_ip(scope),
                method=scope["method"],
                path=scope["path"],
                status=status,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            _request_id.reset(token)


class ToolCallLogMiddleware(Middleware):
    """Logs each tool call: name, user id, duration and outcome; never arguments."""

    async def on_call_tool(self, context, call_next):
        token = get_access_token()
        started = time.monotonic()
        outcome = "error"
        try:
            result = await call_next(context)
            outcome = "ok"
            return result
        finally:
            emit(
                "tool_call",
                request_id=_request_id.get(),
                tool=context.message.name,
                user_id=token.claims.get("sub") if token is not None else None,
                duration_ms=round((time.monotonic() - started) * 1000),
                outcome=outcome,
            )
