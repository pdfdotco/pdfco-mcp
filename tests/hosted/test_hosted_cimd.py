"""CIMD clients: a client may sign in with any token endpoint method it lists."""

import json

import pytest
from fastmcp.server.auth.ssrf import SSRFFetchError, SSRFFetchResponse

import fastmcp.server.auth.cimd as fastmcp_cimd
import pdfco.mcp.hosted.app as hosted_app

from .flow import sign_in

CHATGPT = "https://chatgpt.com/oauth/test/client.json"
CHATGPT_REDIRECT = "https://chatgpt.com/connector/oauth/test"


def chatgpt_document(**changes) -> dict:
    """The shape of ChatGPT's CIMD document: prefers private_key_jwt, lists none."""
    document = {
        "client_id": CHATGPT,
        "client_name": "ChatGPT",
        "redirect_uris": [CHATGPT_REDIRECT],
        "token_endpoint_auth_method": "private_key_jwt",
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_signing_alg": "RS256",
        "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
    }
    document.update(changes)
    return {k: v for k, v in document.items() if v is not None}


@pytest.fixture
def documents(monkeypatch) -> dict:
    """CIMD documents by URL, served to fastmcp's fetcher and to ours.

    Setting `documents["fail_reread"]` makes only our second read fail.
    """
    served: dict = {}

    def fetcher(ours: bool):
        async def fetch(url, **_):
            if ours and served.get("fail_reread"):
                raise SSRFFetchError("unreachable")
            if url not in served:
                raise SSRFFetchError("not found")
            served.setdefault("reads", []).append(("ours" if ours else "fastmcp", url))
            return SSRFFetchResponse(
                content=json.dumps(served[url]).encode(), status_code=200, headers={}
            )

        return fetch

    async def no_dns(url, require_path=False):
        return None

    monkeypatch.setattr(fastmcp_cimd, "ssrf_safe_fetch_response", fetcher(False))
    monkeypatch.setattr(fastmcp_cimd, "validate_url", no_dns)
    monkeypatch.setattr(hosted_app, "ssrf_safe_fetch_response", fetcher(True))
    return served


async def test_a_client_that_lists_none_signs_in_without_an_assertion(
    serve, oauth, documents
):
    documents[CHATGPT] = chatgpt_document()
    async with serve() as http:
        jwt = await sign_in(
            http,
            oauth.add_user("alice", "101", "key-alice"),
            client_id=CHATGPT,
            redirect_uri=CHATGPT_REDIRECT,
        )
    assert jwt


@pytest.mark.parametrize(
    "listed",
    [["private_key_jwt"], None, "none", [None]],
    ids=["without-none", "no-list", "not-a-list", "not-strings"],
)
async def test_a_client_that_does_not_list_none_still_needs_an_assertion(
    serve, oauth, documents, listed
):
    documents[CHATGPT] = chatgpt_document(token_endpoint_auth_methods_supported=listed)
    flow = {}
    async with serve() as http:
        await sign_in(
            http,
            oauth.add_user("alice", "101", "key-alice"),
            flow,
            client_id=CHATGPT,
            redirect_uri=CHATGPT_REDIRECT,
            token_status=401,
        )
    assert flow["token_response"].json()["error"] == "invalid_client"


async def test_a_document_that_cannot_be_read_again_is_not_widened(
    serve, oauth, documents
):
    documents[CHATGPT] = chatgpt_document()
    documents["fail_reread"] = True
    flow = {}
    async with serve() as http:
        await sign_in(
            http,
            oauth.add_user("alice", "101", "key-alice"),
            flow,
            client_id=CHATGPT,
            redirect_uri=CHATGPT_REDIRECT,
            token_status=401,
        )
    assert flow["token_response"].json()["error"] == "invalid_client"


async def test_a_client_that_prefers_none_is_not_read_again(serve, oauth, documents):
    documents[CHATGPT] = chatgpt_document(
        token_endpoint_auth_method="none", jwks_uri=None
    )
    async with serve() as http:
        jwt = await sign_in(
            http,
            oauth.add_user("alice", "101", "key-alice"),
            client_id=CHATGPT,
            redirect_uri=CHATGPT_REDIRECT,
        )
    assert jwt
    assert all(reader == "fastmcp" for reader, _ in documents["reads"])


async def test_the_listed_methods_are_read_once_and_reused(serve, oauth, documents):
    documents[CHATGPT] = chatgpt_document()
    async with serve() as http:
        for user in ("101", "102"):
            await sign_in(
                http,
                oauth.add_user(f"user-{user}", user, f"key-{user}"),
                client_id=CHATGPT,
                redirect_uri=CHATGPT_REDIRECT,
            )
    assert [r for r in documents["reads"] if r[0] == "ours"] == [("ours", CHATGPT)]
