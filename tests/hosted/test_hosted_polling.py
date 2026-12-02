"""S5b: hosted wait_job_completion checks at most every 5 s and gives up within 200 s."""

import pytest
from fastmcp import Client

import pdfco.mcp.tools.apis.job as job_module
from pdfco.mcp import mcp as local_mcp

from .flow import mcp_client, sign_in

ASKED = {"job_id": "JOB123", "interval": 1, "timeout": 600}


@pytest.fixture
def clock(monkeypatch):
    """A fake clock: sleeping advances it instantly and records each interval."""
    state = {"now": 1_000_000.0, "sleeps": []}

    async def sleep(seconds):
        state["sleeps"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(job_module.time, "time", lambda: state["now"])
    monkeypatch.setattr(job_module.asyncio, "sleep", sleep)
    return state


async def test_hosted_call_is_bounded(serve, oauth, api, clock):
    started = clock["now"]
    async with serve() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        async with mcp_client(http, jwt) as client:
            result = await client.call_tool(
                "wait_job_completion", ASKED, raise_on_error=False
            )
    assert "timed out" in result.content[0].text
    assert set(clock["sleeps"]) == {5}
    assert clock["now"] - started <= 200 + 5
    assert len(api.requests) == 41


async def test_local_call_keeps_what_it_asks_for(api, clock):
    started = clock["now"]
    async with Client(local_mcp) as client:
        await client.call_tool(
            "wait_job_completion",
            {**ASKED, "api_key": "local-key"},
            raise_on_error=False,
        )
    assert set(clock["sleeps"]) == {1}
    assert clock["now"] - started > 600


async def test_hosted_schema_shows_the_bounds(serve, oauth):
    async with serve() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        async with mcp_client(http, jwt) as client:
            tools = {t.name: t for t in await client.list_tools()}
    properties = tools["wait_job_completion"].inputSchema["properties"]
    assert properties["interval"]["default"] == 5
    assert properties["timeout"]["default"] == 200
    assert "api_key" not in properties
