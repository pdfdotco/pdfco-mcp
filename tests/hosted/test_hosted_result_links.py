"""Result links: S3 presigned URLs wrapped so a client's added query survives."""

import dataclasses
import json
from contextlib import asynccontextmanager
from urllib.parse import unquote

import httpx
import pytest
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from pdfco.mcp.hosted import app as app_module
from pdfco.mcp.hosted.app import build_hosted_app, build_hosted_server, build_http_app
from pdfco.mcp.hosted.links import (
    DEFAULT_BUCKETS,
    NOT_VALID,
    ResultLinkMiddleware,
    ResultLinks,
    _b64,
)
from pdfco.mcp.hosted.settings import HostedSettings

from .flow import BASE_URL, SETTINGS, mcp_client, sign_in
from .test_hosted_request_log import events  # noqa: F401  (fixture)
from .test_hosted_startup import ENV

S3 = (
    "https://pdf-temp-files.s3.us-west-2.amazonaws.com/ABC/out.pdf"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=3600&X-Amz-Signature=abc123"
)
A = "https://pdf-temp-files.s3.us-west-2.amazonaws.com/A/1.pdf?X-Amz-Signature=1"
B = "https://pdf-temp-files.s3.us-west-2.amazonaws.com/B/2.pdf?X-Amz-Signature=2"
UTM = "&utm_source=chatgpt.com"
LINKS = ResultLinks(BASE_URL, "test-signing-key")
MIDDLEWARE = ResultLinkMiddleware(LINKS)


@pytest.fixture
def serve_links(proxy, api, activation):
    @asynccontextmanager
    async def _serve():
        app = build_http_app(
            build_hosted_server(proxy, activation=activation, result_links=LINKS)
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE_URL
            ) as http:
                http.app = app
                yield http

    return _serve


def path_of(link: str) -> str:
    return link.removeprefix(BASE_URL)


def signed(url: str) -> str:
    payload = _b64(url.encode())
    return f"{payload}.{LINKS._sign(payload)}"


# --- the link itself ---------------------------------------------------------


def test_a_link_names_the_file_and_carries_the_url_in_u():
    link = LINKS.wrap(S3)
    assert link == f"{BASE_URL}/dl/out.pdf?u={signed(S3)}"


@pytest.mark.parametrize(
    ("name", "expected_end"),
    [
        ("%EB%B3%B4" * 40 + ".pdf", "%EB%B3%B4.pdf"),
        ("%EB%B3%B4" * 40, "%EB%B3%B4"),
        ("a" * 300 + ".pdf", "a.pdf"),
        ("a" * 300 + "." + "x" * 20, "a"),
    ],
)
def test_a_long_file_name_keeps_its_extension_and_whole_characters(name, expected_end):
    url = (
        f"https://pdf-temp-files.s3.us-west-2.amazonaws.com/A/{name}?X-Amz-Signature=1"
    )
    shortened = LINKS.wrap(url).removeprefix(f"{BASE_URL}/dl/").split("?")[0]
    assert shortened.endswith(expected_end)
    assert len(shortened) <= 200
    unquote(shortened, errors="strict")


def test_a_file_name_is_percent_encoded():
    url = "https://pdf-temp-files.s3.us-west-2.amazonaws.com/A/John's_r%C3%A9port.pdf?X-Amz-Signature=1"
    assert LINKS.wrap(url).startswith(f"{BASE_URL}/dl/John%27s_r%C3%A9port.pdf?u=")


@pytest.mark.parametrize(
    "added",
    ["", UTM, "?utm_source=chatgpt.com", "&utm_source=chatgpt.com&utm_medium=x"],
)
def test_a_link_unwraps_whatever_a_client_appended(added):
    assert LINKS.unwrap_text(f"split {LINKS.wrap(S3)}{added} now") == f"split {S3} now"


def test_text_that_follows_a_link_in_an_argument_is_kept():
    link = LINKS.wrap(S3)
    assert LINKS.unwrap_text(f"[result]({link}{UTM})") == f"[result]({S3})"
    assert LINKS.unwrap_text(f"{link}{UTM};{link}") == f"{S3};{S3}"
    assert LINKS.unwrap_text(f'<a href="{link}">x</a>') == f'<a href="{S3}">x</a>'
    assert LINKS.unwrap_text(f"<a href='{link}'>x</a>") == f"<a href='{S3}'>x</a>"


@pytest.mark.parametrize(
    "url",
    [
        "https://pdf-temp-files.s3.amazonaws.com/a/b.pdf?X-Amz-Signature=1",
        "https://pdf-temp-files.s3-us-west-2.amazonaws.com/a/b.pdf?X-Amz-Signature=1",
        "https://s3.us-west-2.amazonaws.com/pdf-temp-files/a/b.pdf?X-Amz-Signature=1",
        "https://s3.amazonaws.com/pdf-user-files/a/b.pdf?X-Amz-Signature=1",
        "https://pdf-user-files.s3.us-west-2.amazonaws.com/a/b.pdf?X-Amz-Signature=1",
        "https://pdf-temp-files-stage.s3.us-west-2.amazonaws.com/a/b.pdf?X-Amz-Signature=1",
        "https://pdf-user-files-stage.s3.us-west-2.amazonaws.com/a/b.pdf?X-Amz-Signature=1",
        "https://pdf-temp-files.s3.us-west-2.amazonaws.com/a/John's_report.pdf?X-Amz-Signature=1",
    ],
)
def test_every_pdfco_bucket_and_s3_address_style_is_wrapped(url):
    link = LINKS.wrap_value(url)
    assert link == LINKS.wrap(url)
    assert LINKS.unwrap_text(link + UTM) == url


def test_a_comma_separated_list_keeps_every_url():
    assert LINKS.wrap_value(f"{A},{B}") == f"{LINKS.wrap(A)},{LINKS.wrap(B)}"
    assert LINKS.wrap_value(f"{A}, {B}") == f"{LINKS.wrap(A)}, {LINKS.wrap(B)}"
    assert LINKS.unwrap_text(f"{LINKS.wrap(A)}{UTM},{LINKS.wrap(B)}{UTM}") == f"{A},{B}"
    assert LINKS.unwrap_text(f"{LINKS.wrap(A)}{UTM}, {B}") == f"{A}, {B}"


@pytest.mark.parametrize(
    "value",
    [
        f"Could not read {S3}. Fix the input and try again.",
        f"HTTP 500: see {S3}",
        f"{S3},https://example.com/a.pdf",
        "https://pdfco-test-files.s3.us-west-2.amazonaws.com/a.pdf",
        "https://evil.example/pdf-temp-files.s3.us-west-2.amazonaws.com/x",
        "https://pdf-temp-files.s3.us-west-2.amazonaws.com.evil.example/x",
        "https://xpdf-temp-files.s3.us-west-2.amazonaws.com/x",
        "https://pdf-cache-files.s3.us-west-2.amazonaws.com/x",
        "https://s3.us-west-2.amazonaws.com/pdf-temp-files-other/x",
        "",
    ],
)
def test_only_values_that_are_wholly_result_urls_are_wrapped(value):
    assert LINKS.wrap_value(value) == value


def test_json_text_is_wrapped_value_by_value():
    text = json.dumps(
        {"content": {"url": S3, "urls": [A, B]}, "tips": f"Open {S3} soon."}
    )
    data = json.loads(MIDDLEWARE._wrap_text(text))
    assert data["content"] == {
        "url": LINKS.wrap(S3),
        "urls": [LINKS.wrap(A), LINKS.wrap(B)],
    }
    assert data["tips"] == f"Open {S3} soon."
    assert MIDDLEWARE._wrap_text(f"plain {S3}") == f"plain {S3}"
    assert MIDDLEWARE._wrap_text(S3) == LINKS.wrap(S3)
    untouched = json.dumps({"content": "no links"}, indent=2)
    assert MIDDLEWARE._wrap_text(untouched) == untouched


def test_a_link_signed_with_another_key_is_not_unwrapped():
    other = ResultLinks(BASE_URL, "another-key").wrap(S3)
    assert LINKS.unwrap_text(other) == other


def test_a_signed_url_outside_the_buckets_is_refused():
    payload = _b64(b"https://evil.example/x")
    assert LINKS.unwrap(payload, LINKS._sign(payload)) is None


def test_the_bucket_list_can_be_replaced():
    links = ResultLinks(BASE_URL, "k", ("other-bucket",))
    assert links.wrap_value(S3) == S3
    moved = "https://other-bucket.s3.us-west-2.amazonaws.com/a.pdf?X-Amz-Signature=1"
    assert links.wrap_value(moved) == links.wrap(moved)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        (" , ", None),
        ("a-bucket", ("a-bucket",)),
        (" a-bucket , b-bucket ", ("a-bucket", "b-bucket")),
    ],
)
def test_the_bucket_setting_is_parsed(raw, expected):
    env = {**ENV, "PDFCO_MCP_STORE": "memory"}
    if raw is not None:
        env["PDFCO_MCP_RESULT_LINK_BUCKETS"] = raw
    assert HostedSettings.from_env(env).result_link_buckets == expected


# --- the redirect route ------------------------------------------------------


@pytest.mark.parametrize("added", ["", UTM, "?utm_source=chatgpt.com"])
async def test_the_link_redirects_whatever_a_client_appended(serve_links, added):
    async with serve_links() as http:
        response = await http.get(path_of(LINKS.wrap(S3)) + added)
    assert response.status_code == 302
    assert response.headers["location"] == S3
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_the_file_name_is_not_part_of_the_signature(serve_links):
    async with serve_links() as http:
        response = await http.get(f"/dl/anything.pdf?u={signed(S3)}")
    assert response.status_code == 302
    assert response.headers["location"] == S3


@pytest.mark.parametrize(
    "path",
    [
        "/dl/out.pdf",
        "/dl/out.pdf?u=",
        "/dl/out.pdf?u=not-a-link",
        "/dl/out.pdf?u=.",
        f"/dl/out.pdf?u={_b64(S3.encode())}.forged",
        f"/dl/out.pdf?u={signed('https://evil.example/x')}",
        "/dl/out.pdf?u=abc.%C3%A9",
        "/dl/out.pdf?u=%C3%A9." + LINKS._sign("é"),
        f"/dl/out.pdf?x={signed(S3)}",
    ],
)
async def test_anything_else_is_not_valid(serve_links, path):
    async with serve_links() as http:
        response = await http.get(path)
    assert response.status_code == 404
    assert response.text == NOT_VALID
    assert "location" not in response.headers


async def test_the_log_names_the_route_not_the_link(serve_links, events):  # noqa: F811
    async with serve_links() as http:
        await http.get(path_of(LINKS.wrap(S3)) + UTM)
    lines = [line for line in events() if line["event"] == "http"]
    assert [line["path"] for line in lines] == ["/dl"]
    assert "out.pdf" not in json.dumps(lines)
    assert "pdf-temp-files" not in json.dumps(lines)


# --- tool calls --------------------------------------------------------------


async def test_tool_results_carry_links_and_links_go_back_as_originals(
    serve_links, oauth, api
):
    api.respond(200, {"url": S3, "pageCount": 1, "credits": 2, "remainingCredits": 9})
    async with serve_links() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        async with mcp_client(http, jwt) as client:
            first = await client.call_tool("pdf_to_text", {"url": "https://f/a.pdf"})
            text = json.dumps([block.text for block in first.content])
            assert S3 not in text
            link = LINKS.wrap(S3)
            assert json.dumps(link)[1:-1] in text
            if first.structured_content is not None:
                assert S3 not in json.dumps(first.structured_content)
            await client.call_tool("pdf_info_reader", {"url": link + UTM})
    assert api.last_payload["url"] == S3


async def test_a_merge_of_two_result_links_sends_both_urls(serve_links, oauth, api):
    async with serve_links() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        async with mcp_client(http, jwt) as client:
            await client.call_tool(
                "pdf_merge",
                {"url": f"{LINKS.wrap(A)}{UTM},{LINKS.wrap(B)}{UTM}"},
            )
    assert api.last_payload["url"] == f"{A},{B}"


async def test_a_rebuilt_result_keeps_its_error_flag_and_meta():
    class Message:
        arguments = {"url": LINKS.wrap(S3) + UTM}

    class Context:
        message = Message()

    seen = {}

    async def call_next(context):
        seen["url"] = context.message.arguments["url"]
        return ToolResult(
            content=[TextContent(type="text", text=json.dumps({"url": S3}))],
            structured_content={"url": S3},
            meta={"k": "v"},
            is_error=True,
        )

    result = await MIDDLEWARE.on_call_tool(Context(), call_next)
    assert seen["url"] == S3
    assert result.is_error is True
    assert result.meta == {"k": "v"}
    assert result.structured_content == {"url": LINKS.wrap(S3)}
    assert json.loads(result.content[0].text) == {"url": LINKS.wrap(S3)}


def test_the_built_app_serves_links():
    app = build_hosted_app(SETTINGS)
    assert "/dl/{link}" in {getattr(route, "path", None) for route in app.routes}


@pytest.mark.parametrize(
    ("buckets", "expected"),
    [(None, DEFAULT_BUCKETS), (("moved-bucket",), ("moved-bucket",))],
)
def test_the_built_app_uses_the_bucket_setting(monkeypatch, buckets, expected):
    seen = []

    def record(base_url, key, names):
        seen.append(names)
        return ResultLinks(base_url, key, names)

    monkeypatch.setattr(app_module, "ResultLinks", record)
    build_hosted_app(dataclasses.replace(SETTINGS, result_link_buckets=buckets))
    assert seen == [expected]
