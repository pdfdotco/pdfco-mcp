"""One JSON line per HTTP request and per tool call, and nothing sensitive in either.

HTTP line: request id, client IP (as the load balancer saw it), method, path
without the query, status, duration. Tool line: the same request id, tool name,
user id, duration, outcome. Token refusal line: why POST /token refused a
request, and the request's field names and non-secret values.
Tokens, API keys, file URLs, tool arguments and query strings are never logged;
query strings carry OAuth codes and state (`/auth/callback?code=...`), which is
also why uvicorn's own access log is turned off in hosted mode.
"""

import base64
import binascii
import json
import logging
import time
import uuid
from contextvars import ContextVar
from urllib.parse import parse_qs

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


TOKEN_PATH = "/token"

# Form fields whose values are logged. Everything else is logged by name only:
# codes, verifiers, refresh tokens, secrets and the assertion itself never are.
_LOGGED_TOKEN_FIELDS = ("grant_type", "client_id", "client_assertion_type")
_LOGGED_ASSERTION_HEADER = ("alg", "kid", "typ")


def _assertion_header(assertion: str) -> dict | None:
    """The JWT header of a client assertion; never its payload or signature."""
    try:
        segment = assertion.split(".", 1)[0]
        header = json.loads(
            base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        )
    except (ValueError, binascii.Error):
        return None
    if not isinstance(header, dict):
        return None
    return {
        k: header[k] for k in _LOGGED_ASSERTION_HEADER if isinstance(header.get(k), str)
    }


def _token_request_shape(scope: Scope, body: bytes) -> dict:
    authorization = _header(scope, b"authorization")
    shape: dict = {
        "authorization_scheme": authorization.split(" ", 1)[0]
        if authorization
        else None
    }
    try:
        form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        form = {}
    shape["form_keys"] = sorted(form)
    for name in _LOGGED_TOKEN_FIELDS:
        shape[name] = form[name][0] if name in form else None
    assertion = form.get("client_assertion", [None])[0]
    shape["assertion"] = _assertion_header(assertion) if assertion else None
    return shape


def _token_error(body: bytes) -> dict:
    try:
        error = json.loads(body)
    except ValueError:
        return {"error": None, "error_description": None}
    if not isinstance(error, dict):
        error = {}
    return {k: error.get(k) for k in ("error", "error_description")}


class TokenRefusalLogMiddleware:
    """Logs why POST /token refused a request, and what the request looked like.

    The SDK answers a refused token request with an OAuth error body but logs
    nothing, so a client that cannot complete sign-in leaves only a status code
    behind. This adds one `token_refused` line per 4xx, with the server's own
    error and the request's shape. It reads the request body and hands the same
    bytes to the app, and never changes the response.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"] == TOKEN_PATH
        ):
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # The client went away before the body arrived; nothing to log.
                await self.app(scope, _replay([message], receive), send)
                return
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)

        status = 0
        response: list[bytes] = []

        async def recording_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and 400 <= status < 500:
                response.append(message.get("body", b""))
            await send(message)

        await self.app(
            scope,
            _replay(
                [{"type": "http.request", "body": body, "more_body": False}], receive
            ),
            recording_send,
        )
        if 400 <= status < 500:
            try:
                emit(
                    "token_refused",
                    request_id=_request_id.get(),
                    status=status,
                    **_token_error(b"".join(response)),
                    **_token_request_shape(scope, body),
                )
            except Exception:  # logging must never break the response path
                events.exception("Could not log a refused token request")


def _replay(messages: list[Message], receive: Receive) -> Receive:
    pending = list(messages)

    async def replay() -> Message:
        if pending:
            return pending.pop(0)
        return await receive()

    return replay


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
