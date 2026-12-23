"""Tells the OAuth proxy whether a token request carries a client assertion.

`PdfcoOAuthProxy.get_client` lets a CIMD client that lists `none` sign in
without an assertion, but only when the request it is answering has none.
fastmcp asks for the client before it reads the assertion, and `get_client`
does not see the request, so this middleware reads the body of POST /token
first and records the answer for the rest of that request.

Remove this module and the `get_client` override once fastmcp chooses the
method from a CIMD document's token_endpoint_auth_methods_supported.
"""

from contextvars import ContextVar
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Message, Receive, Scope, Send

TOKEN_PATH = "/token"
ASSERTION_FIELDS = ("client_assertion", "client_assertion_type")

# False only when the current request is POST /token with a form body that has
# no assertion field. True when it has one, None outside such a request or when
# the body cannot be read as a form.
token_request_has_assertion: ContextVar[bool | None] = ContextVar(
    "token_request_has_assertion", default=None
)


def has_assertion(scope: Scope, body: bytes) -> bool | None:
    content_type = dict(scope.get("headers", [])).get(b"content-type", b"")
    media_type = content_type.split(b";", 1)[0].strip().lower()
    if media_type != b"application/x-www-form-urlencoded":
        return None
    try:
        form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return None
    return any(field in form for field in ASSERTION_FIELDS)


class TokenAssertionMiddleware:
    """Records whether POST /token carries a client assertion; changes nothing else."""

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

        messages: list[Message] = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        body = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.request"
        )
        complete = messages[-1]["type"] == "http.request"

        async def replay() -> Message:
            if messages:
                return messages.pop(0)
            return await receive()

        reset = token_request_has_assertion.set(
            has_assertion(scope, body) if complete else None
        )
        try:
            await self.app(scope, replay, send)
        finally:
            token_request_has_assertion.reset(reset)
