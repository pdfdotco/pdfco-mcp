"""Result links: S3 presigned URLs wrapped so a client's added query survives."""

import dataclasses
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from pdfco.mcp.hosted import request_log
from pdfco.mcp.hosted.app import build_hosted_app, build_http_app, build_hosted_server
from pdfco.mcp.hosted import app as app_module
from pdfco.mcp.hosted.links import DEFAULT_BUCKETS, ResultLinks, _b64
from pdfco.mcp.hosted.settings import HostedSettings

from .flow import BASE_URL, SETTINGS, mcp_client, sign_in
from .test_hosted_request_log import events  # noqa: F401  (fixture)
from .test_hosted_startup import ENV

S3 = (
    "https://pdf-temp-files.s3.us-west-2.amazonaws.com/ABC/out.pdf"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=3600&X-Amz-Signature=abc123"
)
LINKS = ResultLinks(BASE_URL, "test-signing-key")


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


# --- the link itself ---------------------------------------------------------


def test_a_link_round_trips_and_ignores_text_around_it():
    link = LINKS.wrap(S3)
    assert link.startswith(f"{BASE_URL}/dl/")
    assert LINKS.wrap_text(f"Download: {S3} (expires)") == f"Download: {link} (expires)"
    assert (
        LINKS.unwrap_text(f"split {link}?utm_source=chatgpt.com now")
        == f"split {S3} now"
    )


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
    ],
)
def test_every_pdfco_bucket_and_s3_address_style_is_wrapped(url):
    link = LINKS.wrap_text(url)
    assert link != url
    assert LINKS.unwrap_text(link + "?utm_source=chatgpt.com") == url


def test_the_bucket_list_can_be_replaced():
    links = ResultLinks(BASE_URL, "k", ("other-bucket",))
    assert links.wrap_text(S3) == S3
    moved = "https://other-bucket.s3.us-west-2.amazonaws.com/a.pdf?X-Amz-Signature=1"
    assert links.wrap_text(moved) != moved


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


def test_other_urls_are_left_alone():
    for url in (
        "https://pdfco-test-files.s3.us-west-2.amazonaws.com/a.pdf",
        "https://evil.example/pdf-temp-files.s3.us-west-2.amazonaws.com/x",
        "https://pdf-temp-files.s3.us-west-2.amazonaws.com.evil.example/x",
        "https://xpdf-temp-files.s3.us-west-2.amazonaws.com/x",
        "https://pdf-cache-files.s3.us-west-2.amazonaws.com/x",
        "https://s3.us-west-2.amazonaws.com/pdf-temp-files-other/x",
    ):
        assert LINKS.wrap_text(url) == url


def test_a_link_signed_with_another_key_is_not_unwrapped():
    other = ResultLinks(BASE_URL, "another-key").wrap(S3)
    assert LINKS.unwrap_text(other) == other


def test_a_signed_url_outside_the_bucket_is_refused():
    payload = _b64(b"https://evil.example/x")
    assert LINKS.unwrap(payload, LINKS._sign(payload)) is None


# --- the redirect route ------------------------------------------------------


async def test_the_link_redirects_even_with_utm_source_added(serve_links):
    async with serve_links() as http:
        response = await http.get(path_of(LINKS.wrap(S3)) + "?utm_source=chatgpt.com")
    assert response.status_code == 302
    assert response.headers["location"] == S3
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize(
    "path",
    [
        "/dl/not-a-link",
        "/dl/.",
        "/dl/" + _b64(S3.encode()) + ".forged",
        "/dl/"
        + _b64(b"https://evil.example/x")
        + "."
        + LINKS._sign(_b64(b"https://evil.example/x")),
        "/dl/" + "%%%" + "." + LINKS._sign("%%%"),
    ],
)
async def test_anything_else_is_not_found(serve_links, path):
    async with serve_links() as http:
        response = await http.get(path)
    assert response.status_code == 404
    assert "location" not in response.headers


async def test_the_log_names_the_route_not_the_link(serve_links, events):  # noqa: F811
    async with serve_links() as http:
        await http.get(path_of(LINKS.wrap(S3)) + "?utm_source=chatgpt.com")
    lines = [line for line in events() if line["event"] == "http"]
    assert [line["path"] for line in lines] == ["/dl"]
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
            assert link in text
            await client.call_tool(
                "pdf_info_reader", {"url": link + "?utm_source=chatgpt.com"}
            )
    assert api.last_payload["url"] == S3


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
