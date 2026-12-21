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
                path=scope["path"],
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
JWT_BEARER_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
_ASSERTION_TYPES = frozenset({JWT_BEARER_ASSERTION_TYPE})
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


# The error descriptions the MCP SDK and fastmcp give for a refused token
# request, in the versions this package locks and the newest ones it was
# tested with. "{}" marks a value the
# message is built from; some of those come from the request (a grant_type,
# an assertion's jti or kid), so they are logged as "…" and the rest of the
# message as is. A description that matches none of these is logged as
# "unrecognized", so a new message in a later release cannot bring a value
# into the line unchecked.
_ASSERTION_PROBLEMS = (
    "Invalid JWT assertion",
    "Invalid JWT assertion: {}",
    "Unsupported assertion algorithm: {}",
    "CIMD document must have jwks_uri or jwks for private_key_jwt",
    "Assertion must include exp claim",
    "Assertion has expired",
    "Assertion iat is in the future",
    "Assertion lifetime too long: {}s (max {}s)",
    "Assertion exp too far in future (max {}s)",
    "Assertion sub claim must be {}",
    "Assertion must include jti claim",
    "Assertion replay detected: jti {} already used",
    "Server overloaded, please retry",
    "Failed to extract key ID from token: {}",
    "JWKS document contains no keys",
    "No matching key found for kid={} in JWKS",
    "Failed to convert JWK to PEM: {}",
    "Client must have CIMD document for private_key_jwt",
    "CIMD document must specify private_key_jwt auth method",
)
_TOKEN_ERROR_DESCRIPTIONS = (
    # mcp.server.auth.handlers.token (2.3 and 2.4)
    "Unsupported grant type (supported grant types are {})",
    "The grant type is not supported by this authorization server",
    "Client was not registered with grant type {}",
    "authorization code does not exist",
    "authorization code has expired",
    "redirect_uri did not match the one used when creating auth code",
    "incorrect code_verifier",
    "refresh token does not exist",
    "refresh token has expired",
    "cannot request scope `{}` not provided by refresh token",
    "The JWT bearer grant is not supported by this authorization server",
    "The JWT bearer grant requires a confidential client",
    # mcp.server.auth.middleware.client_auth
    "Missing client_id",
    "Invalid client_id",
    "Missing or invalid Basic authentication in Authorization header",
    "Client ID mismatch in Basic auth",
    "Invalid Basic authentication header",
    "Unsupported auth method: {}",
    "Client is registered for secret-based authentication but has no stored secret",
    "Client secret is required",
    "Invalid client_secret",
    "Client secret has expired",
    # fastmcp.server.auth.auth (private_key_jwt client authentication)
    "Missing client_assertion",
    "Invalid client assertion",
    "Missing client assertion subject",
    "Invalid client_assertion_type: expected " + JWT_BEARER_ASSERTION_TYPE,
    "Client does not use private_key_jwt",
    *("Invalid client assertion: " + problem for problem in _ASSERTION_PROBLEMS),
    # fastmcp.server.auth.oauth_proxy
    "Authorization code not found",
    "Client ID is required",
    "Invalid identity assertion",
    "Resource does not match this server",
    "Invalid refresh token",
    "Refresh token mapping not found",
    "Upstream token not found",
    "Refresh not supported for this token",
    "Upstream refresh token was rejected",
    "Upstream access token has a non-positive expires_in",
)


def _template_pattern(template: str) -> re.Pattern[str]:
    return re.compile(
        "(?:.*?)".join(re.escape(part) for part in template.split("{}")), re.DOTALL
    )


_DESCRIPTION_TEMPLATES = tuple(
    (_template_pattern(t), t.replace("{}", "…")) for t in _TOKEN_ERROR_DESCRIPTIONS
)

# A request that fails the SDK's form validation is described one problem per
# line as "<field path>: <pydantic message>". The field path is made of the
# model's own names; of pydantic's messages only those that never repeat the
# input are kept, and the one that does (an unknown grant_type) is masked.
_VALIDATION_LINE = re.compile(r"([A-Za-z_.:-]*): (.*)", re.DOTALL)
_GRANT_TAG = _template_pattern(
    "Input tag '{}' found using 'grant_type' does not match any of the expected tags: {}"
)
_VALIDATION_MESSAGES = re.compile(
    r"Field required|Input should be a valid \w+(?:, [\w ]+)?"
    r"|Input should be '[\w:.-]+'(?:, '[\w:.-]+')*(?: or '[\w:.-]+')?"
    r"|String should have (?:at least|at most) \d+ characters?"
)


def _known_description(description: object) -> str | None:
    """Return the description with request values masked, or "unrecognized"."""
    if description is None:
        return None
    if not isinstance(description, str):
        return UNRECOGNIZED
    for pattern, masked in _DESCRIPTION_TEMPLATES:
        if pattern.fullmatch(description):
            return masked
    lines = description.split("\n")
    known = []
    for line in lines:
        match = _VALIDATION_LINE.fullmatch(line)
        if match is None:
            return UNRECOGNIZED
        path, message = match.groups()
        if _GRANT_TAG.fullmatch(message):
            message = "Input tag '…' found using 'grant_type' does not match any of the expected tags"
        elif not _VALIDATION_MESSAGES.fullmatch(message):
            return UNRECOGNIZED
        known.append(f"{path}: {message}")
    return "\n".join(known)


def _token_error(body: bytes) -> dict:
    try:
        error = json.loads(body)
    except ValueError:
        return {"error": None, "error_description": None}
    if not isinstance(error, dict):
        error = {}
    return {
        "error": error.get("error"),
        "error_description": _known_description(error.get("error_description")),
    }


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
