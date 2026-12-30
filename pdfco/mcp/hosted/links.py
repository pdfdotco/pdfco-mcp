"""Result links that still open after a client adds query parameters.

PDF.co returns results as S3 presigned URLs. Their signature covers the whole
query string, so a client that appends anything, as ChatGPT does with
`utm_source=chatgpt.com`, gets 403 SignatureDoesNotMatch. The hosted server
therefore hands out `{base_url}/dl/<file name>?u=<url>.<signature>` instead,
which answers with a redirect to the original URL and ignores every other
query argument.

Nothing is stored: the link carries the original URL and an HMAC over it, so
rotating the JWT signing key invalidates links already handed out. Only
PDF.co's buckets are ever a redirect target, and a link the model passes back
as a tool argument is turned into the original before the tool runs, so the
PDF.co API receives the same URLs it does today. The file name only keeps
downloads such as `curl -L -O` and the extension working; it is not signed.
The signed URL sits in the `u` query argument because WAF data protection can
redact a query argument in sampled requests but not the URI path.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

LINK_PATH = "/dl"
LINK_ARGUMENT = "u"
# PDF.co's result and file-storage buckets, production and stage. Override
# with PDFCO_MCP_RESULT_LINK_BUCKETS if they ever change.
DEFAULT_BUCKETS = (
    "pdf-temp-files",
    "pdf-user-files",
    "pdf-temp-files-stage",
    "pdf-user-files-stage",
)
# Characters of a presigned URL. A comma ends one: tools such as pdf_merge take
# comma-separated lists, and PDF.co file names never carry a raw comma. An
# apostrophe does not: the .NET SDK leaves it unencoded in paths.
_URL_CHARS = r"[^\s\"<>\\,]+"
_B64URL = r"[A-Za-z0-9_-]+"
# What a client may add after a link, with `&` or, appending blindly, `?`:
# utm-style parameters only, so text that follows a link in an argument, such
# as `)` or `;`, is kept.
_ADDED_QUERY = r"(?:[?&][A-Za-z0-9_.~%=&+-]*)?"
NOT_VALID = "This download link is not valid. Run the tool again to get a new link."


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def result_url_pattern(buckets: tuple[str, ...]) -> re.Pattern:
    """Presigned URLs of these buckets, virtual-hosted or path-style."""
    names = "|".join(re.escape(b) for b in buckets)
    region = r"(?:[.-][a-z0-9-]+)?"
    return re.compile(
        rf"https://(?:(?:{names})\.s3{region}\.amazonaws\.com/"
        rf"|s3{region}\.amazonaws\.com/(?:{names})/){_URL_CHARS}"
    )


_NAME_LIMIT = 200


def _file_name(url: str) -> str:
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "file"
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or len(extension) > 10:
        stem, extension = name, ""
    suffix = quote(f".{extension}", safe="") if extension else ""
    # Shorten the stem a character at a time, so the extension stays and no
    # character is cut in the middle of its encoding.
    while stem and len(quote(stem, safe="")) + len(suffix) > _NAME_LIMIT:
        stem = stem[:-1]
    return f"{quote(stem, safe='')}{suffix}" or "file"


class ResultLinks:
    def __init__(
        self,
        base_url: str,
        signing_key: str,
        buckets: tuple[str, ...] = DEFAULT_BUCKETS,
    ):
        self.prefix = f"{base_url.rstrip('/')}{LINK_PATH}/"
        self._key = hmac.new(
            signing_key.encode(), b"pdfco-mcp result links v1", hashlib.sha256
        ).digest()
        self._result_url = result_url_pattern(buckets)
        self._link = re.compile(
            re.escape(self.prefix)
            + rf"[^\s\"'<>\\?,]*\?{LINK_ARGUMENT}=({_B64URL})\.({_B64URL}){_ADDED_QUERY}"
        )

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())

    def wrap(self, url: str) -> str:
        payload = _b64(url.encode())
        return f"{self.prefix}{_file_name(url)}?{LINK_ARGUMENT}={payload}.{self._sign(payload)}"

    def unwrap(self, payload: str, signature: str) -> str | None:
        """The original URL, or None for a forged or malformed link."""
        # compare_digest refuses non-ASCII strings, so check the alphabet first.
        if not (re.fullmatch(_B64URL, payload) and re.fullmatch(_B64URL, signature)):
            return None
        if not hmac.compare_digest(self._sign(payload), signature):
            return None
        try:
            url = _unb64(payload).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        return url if self._result_url.fullmatch(url) else None

    def wrap_value(self, value: str) -> str:
        """Wrap a value that is wholly a result URL or a comma-separated list of them."""
        parts = value.split(",")
        if all(self._result_url.fullmatch(part.strip()) for part in parts):
            return ",".join(
                part.replace(part.strip(), self.wrap(part.strip())) for part in parts
            )
        return value

    def unwrap_text(self, text: str) -> str:
        def original(m: re.Match) -> str:
            return self.unwrap(m.group(1), m.group(2)) or m.group(0)

        return self._link.sub(original, text)

    async def redirect(self, request: Request) -> Response:
        # A client that appends `?utm_source=...` blindly extends the value.
        match = re.match(
            rf"({_B64URL})\.({_B64URL})", request.query_params.get(LINK_ARGUMENT, "")
        )
        url = self.unwrap(*match.groups()) if match else None
        if url is None:
            return PlainTextResponse(NOT_VALID, status_code=404)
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

    def _wrap_text(self, text: str) -> str:
        # Tool results arrive as JSON text; prose is left alone.
        try:
            data = json.loads(text)
        except ValueError:
            return self.links.wrap_value(text)
        wrapped = _map_strings(data, self.links.wrap_value)
        return text if wrapped == data else json.dumps(wrapped, ensure_ascii=False)

    async def on_call_tool(self, context, call_next):
        arguments = context.message.arguments
        if arguments:
            context.message.arguments = _map_strings(arguments, self.links.unwrap_text)
        result = await call_next(context)
        if not isinstance(result, ToolResult):
            return result
        content = [
            block.model_copy(update={"text": self._wrap_text(block.text)})
            if isinstance(block, TextContent)
            else block
            for block in result.content
        ]
        structured = _map_strings(result.structured_content, self.links.wrap_value)
        return result.model_copy(
            update={"content": content, "structured_content": structured}
        )
