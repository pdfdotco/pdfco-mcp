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
import re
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
                # A result link carries a download URL; log only the route.
                path="/dl" if scope["path"].startswith("/dl/") else scope["path"],
                status=status,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            _request_id.reset(token)


TOKEN_PATH = "/token"

# Only fixed vocabulary reaches the log. A refused request can carry anything,
# so client-supplied text is logged only when it is one of these known values,
# and as "unrecognized" otherwise. Codes, verifiers, refresh tokens, secrets and
# the assertion itself are never logged, only the names of the fields.
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
_CONTENT_TYPES = {
    FORM_CONTENT_TYPE: "form",
    "application/json": "json",
    "multipart/form-data": "multipart",
}
UNRECOGNIZED = "unrecognized"
_TOKEN_FIELDS = frozenset(
    {
        "grant_type",
        "code",
        "redirect_uri",
        "code_verifier",
        "client_id",
        "client_secret",
        "client_assertion_type",
        "client_assertion",
        "refresh_token",
        "scope",
        "resource",
        "assertion",
    }
)
_GRANT_TYPES = frozenset(
    {
        "authorization_code",
        "refresh_token",
        "client_credentials",
        "password",
        "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "urn:ietf:params:oauth:grant-type:token-exchange",
        "urn:ietf:params:oauth:grant-type:device_code",
    }
)
_ASSERTION_TYPES = frozenset({"urn:ietf:params:oauth:client-assertion-type:jwt-bearer"})
_AUTHORIZATION_SCHEMES = {"basic": "Basic", "bearer": "Bearer", "dpop": "DPoP"}
_JWS_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES384",
        "ES512",
        "EdDSA",
        "HS256",
        "HS384",
        "HS512",
        "none",
    }
)
_JWT_TYPES = frozenset({"JWT", "client-authentication+jwt"})
# A key id is the client's public key label; anything else is not logged.
_KEY_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def _known(value: str | None, known: frozenset[str]) -> str | None:
    if value is None:
        return None
    return value if value in known else UNRECOGNIZED


def _known_ignoring_case(value: str | None, known: frozenset[str]) -> str | None:
    """Like `_known`, for header values that clients may send in any case."""
    if value is None:
        return None
    canonical = {k.lower(): k for k in known}
    return canonical.get(value.lower(), UNRECOGNIZED)


def _authorization_scheme(authorization: str | None) -> str | None:
    """`Basic`, `Bearer` or `DPoP`, or "unrecognized"; never the credential.

    A header with no space after the first word is a bare value, which may be
    the credential itself, so it is never treated as a scheme.
    """
    if authorization is None:
        return None
    scheme, space, rest = authorization.partition(" ")
    if not space or not rest.strip():
        return UNRECOGNIZED
    return _AUTHORIZATION_SCHEMES.get(scheme.lower(), UNRECOGNIZED)


def _assertion_header(assertion: str) -> dict | None:
    """Known values from a client assertion's JWT header; never its payload or signature."""
    try:
        segment = assertion.split(".", 1)[0]
        header = json.loads(
            base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        )
    except (ValueError, binascii.Error):
        return None
    if not isinstance(header, dict):
        return None
    kid = header.get("kid")
    return {
        "alg": _known_ignoring_case(_text(header.get("alg")), _JWS_ALGORITHMS),
        "kid": (
            None
            if kid is None
            else kid
            if isinstance(kid, str) and _KEY_ID.fullmatch(kid)
            else UNRECOGNIZED
        ),
        "typ": _known_ignoring_case(_text(header.get("typ")), _JWT_TYPES),
    }


def _text(value) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else UNRECOGNIZED


def _token_request_shape(scope: Scope, body: bytes) -> dict:
    shape: dict = {
        "authorization_scheme": _authorization_scheme(_header(scope, b"authorization")),
        "content_type": None,
        "form_keys": None,
        "unexpected_field_count": None,
        "grant_type": None,
        "client_id": None,
        "client_assertion_type": None,
        "assertion": None,
    }
    content_type = _header(scope, b"content-type")
    if content_type is not None:
        media_type = content_type.split(";", 1)[0].strip().lower()
        shape["content_type"] = _CONTENT_TYPES.get(media_type, UNRECOGNIZED)
    # Only a form is parsed: it is what the token endpoint accepts.
    if shape["content_type"] != "form":
        return shape
    try:
        form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return shape
    shape["form_keys"] = sorted(name for name in form if name in _TOKEN_FIELDS)
    shape["unexpected_field_count"] = sum(
        1 for name in form if name not in _TOKEN_FIELDS
    )

    def first(name: str) -> str | None:
        return form[name][0] if name in form else None

    shape["grant_type"] = _known(first("grant_type"), _GRANT_TYPES)
    # The client's identifier: a public URL for CIMD clients, a server-issued
    # id for registered ones. Without it a refusal cannot be tied to a client.
    shape["client_id"] = first("client_id")
    shape["client_assertion_type"] = _known(
        first("client_assertion_type"), _ASSERTION_TYPES
    )
    assertion = first("client_assertion")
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
