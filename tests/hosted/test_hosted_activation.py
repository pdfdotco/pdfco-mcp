"""S5a: PDFCO_MCP_ALLOWED_USERS decides who may run tools."""

import dataclasses
import logging

import pytest

from pdfco.mcp.hosted.activation import NOT_OPEN, Activation
from pdfco.mcp.hosted.app import build_hosted_app
from pdfco.mcp.hosted.settings import HostedSettings

from .flow import SETTINGS, mcp_client, sign_in
from .test_hosted_startup import ENV

TOOL = ("pdf_info_reader", {"url": "https://f/a.pdf"})


async def call_as(http, oauth, name: str, sub: str):
    jwt = await sign_in(http, oauth.add_user(name, sub, f"key-{name}"))
    async with mcp_client(http, jwt) as client:
        tools = await client.list_tools()
        result = await client.call_tool(*TOOL, raise_on_error=False)
    return tools, result


@pytest.mark.parametrize(
    ("raw", "everyone", "ids"),
    [
        (None, False, set()),
        ("", False, set()),
        ("   ", False, set()),
        ("*", True, set()),
        (" * ", True, set()),
        ("101", False, {"101"}),
        ("101, 202 ,303", False, {"101", "202", "303"}),
    ],
)
def test_readable_values(raw, everyone, ids):
    activation = Activation.parse(raw)
    assert activation.everyone is everyone
    assert activation.user_ids == frozenset(ids)


@pytest.mark.parametrize("raw", ["*,101", "abc", "1,,2", "101;202", "**", "-1"])
def test_unreadable_values_keep_the_server_closed(raw, caplog):
    with caplog.at_level(logging.WARNING, logger="pdfco.mcp.hosted.activation"):
        activation = Activation.parse(raw)
    assert activation == Activation()
    assert not activation.allows("101")
    assert any("stays closed" in r.getMessage() for r in caplog.records)
    assert raw not in " ".join(r.getMessage() for r in caplog.records)


def test_settings_carry_the_raw_value():
    assert HostedSettings.from_env(ENV).allowed_users is None
    env = {**ENV, "PDFCO_MCP_ALLOWED_USERS": "101"}
    assert HostedSettings.from_env(env).allowed_users == "101"


@pytest.mark.parametrize("activation", [Activation()])
async def test_closed_refuses_tools_but_not_sign_in(serve, oauth, api, activation):
    async with serve() as http:
        tools, result = await call_as(http, oauth, "alice", "101")
    assert any(t.name == TOOL[0] for t in tools)
    assert result.is_error
    assert result.content[0].text == NOT_OPEN
    assert api.requests == []


@pytest.mark.parametrize("activation", [Activation(user_ids=frozenset({"101"}))])
async def test_a_list_admits_only_its_users(serve, oauth, api, activation):
    async with serve() as http:
        _, listed = await call_as(http, oauth, "alice", "101")
        _, unlisted = await call_as(http, oauth, "bob", "202")
    assert not listed.is_error
    assert unlisted.is_error and unlisted.content[0].text == NOT_OPEN
    assert [r.headers["x-api-key"] for r in api.requests] == ["key-alice"]


@pytest.mark.parametrize("activation", [Activation(everyone=True)])
async def test_everyone_admits_every_user(serve, oauth, api, activation):
    async with serve() as http:
        _, first = await call_as(http, oauth, "alice", "101")
        _, second = await call_as(http, oauth, "bob", "202")
    assert not first.is_error and not second.is_error
    assert sorted(r.headers["x-api-key"] for r in api.requests) == [
        "key-alice",
        "key-bob",
    ]


@pytest.mark.parametrize(
    ("raw", "state"),
    [
        (None, "closed"),
        ("101,202", "open to 2 listed users"),
        ("*", "open to everyone"),
    ],
)
def test_the_built_app_uses_the_setting(raw, state, caplog):
    settings = dataclasses.replace(SETTINGS, allowed_users=raw)
    with caplog.at_level(logging.INFO, logger="pdfco.mcp.hosted.app"):
        build_hosted_app(settings)
    assert f"Hosted server is {state}" in caplog.text
