"""Result links that still open after a client adds query parameters.

PDF.co returns results as S3 presigned URLs. Their signature covers the whole
query string, so a client that appends anything, as ChatGPT does with
`utm_source=chatgpt.com`, gets 403 SignatureDoesNotMatch. The hosted server
therefore hands out `{base_url}/dl/<url>.<signature>` instead, which answers
with a redirect to the original URL and ignores its own query string.

Nothing is stored: the link carries the original URL and an HMAC over it. Only
PDF.co's result bucket is ever a redirect target, and a link the model passes
back as a tool argument is turned into the original before the tool runs, so
the PDF.co API receives the same URLs it does today.
"""

import base64
import binascii
import hashlib
import hmac
import re
from typing import Any

from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

LINK_PATH = "/dl"
# PDF.co's result and file-storage buckets, production and stage. Override
# with PDFCO_MCP_RESULT_LINK_BUCKETS if they ever change.
DEFAULT_BUCKETS = (
    "pdf-temp-files",
    "pdf-user-files",
    "pdf-temp-files-stage",
    "pdf-user-files-stage",
)
_URL_END = r"[^\s\"'<>\\]+"


def result_url_pattern(buckets: tuple[str, ...]) -> re.Pattern:
    """Presigned URLs of these buckets, virtual-hosted or path-style."""
    names = "|".join(re.escape(b) for b in buckets)
    region = r"(?:[.-][a-z0-9-]+)?"
    return re.compile(
        rf"https://(?:(?:{names})\.s3{region}\.amazonaws\.com/"
        rf"|s3{region}\.amazonaws\.com/(?:{names})/){_URL_END}"
    )


_KEY_LABEL = b"pdfco-mcp result links v1"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ResultLinks:
    def __init__(
        self,
        base_url: str,
        signing_key: str,
        buckets: tuple[str, ...] = DEFAULT_BUCKETS,
    ):
        self._result_url = result_url_pattern(buckets)
        self.prefix = f"{base_url.rstrip('/')}{LINK_PATH}/"
        self._key = hmac.new(signing_key.encode(), _KEY_LABEL, hashlib.sha256).digest()
        # A link, and whatever query string a client appended to it.
        self._link = re.compile(
            re.escape(self.prefix)
            + r"([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)(?:\?"
            + _URL_END
            + ")?"
        )

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())

    def wrap(self, url: str) -> str:
        payload = _b64(url.encode())
        return f"{self.prefix}{payload}.{self._sign(payload)}"

    def unwrap(self, payload: str, signature: str) -> str | None:
        """The original URL, or None for a forged or malformed link."""
        if not hmac.compare_digest(self._sign(payload), signature):
            return None
        try:
            url = _unb64(payload).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        return url if self._result_url.fullmatch(url) else None

    def wrap_text(self, text: str) -> str:
        return self._result_url.sub(lambda m: self.wrap(m.group(0)), text)

    def unwrap_text(self, text: str) -> str:
        def original(m: re.Match) -> str:
            return self.unwrap(m.group(1), m.group(2)) or m.group(0)

        return self._link.sub(original, text)

    async def redirect(self, request: Request) -> Response:
        payload, _, signature = request.path_params["link"].rpartition(".")
        url = self.unwrap(payload, signature) if payload else None
        if url is None:
            return PlainTextResponse("Not found", status_code=404)
        return RedirectResponse(
            url,
            status_code=302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )


def _map_strings(value: Any, fn) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, list):
        return [_map_strings(v, fn) for v in value]
    if isinstance(value, dict):
        return {k: _map_strings(v, fn) for k, v in value.items()}
    return value


class ResultLinkMiddleware(Middleware):
    """Wraps result URLs in tool results and unwraps links in tool arguments."""

    def __init__(self, links: ResultLinks):
        self.links = links

    async def on_call_tool(self, context, call_next):
        arguments = context.message.arguments
        if arguments:
            context.message.arguments = _map_strings(arguments, self.links.unwrap_text)
        result = await call_next(context)
        if not isinstance(result, ToolResult):
            return result
        content = [
            block.model_copy(update={"text": self.links.wrap_text(block.text)})
            if isinstance(block, TextContent)
            else block
            for block in result.content
        ]
        structured = _map_strings(result.structured_content, self.links.wrap_text)
        return ToolResult(
            content=content, structured_content=structured, meta=result.meta
        )
