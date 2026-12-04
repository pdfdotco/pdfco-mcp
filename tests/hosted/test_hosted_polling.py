"""S5b: hosted wait_job_completion checks at most every 5 s and gives up within 200 s."""

import asyncio
import time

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
    # Checks at 0, 5, ..., 195 s, then the deadline: never past 200 s.
    assert clock["now"] - started == 200
    assert len(api.requests) == 40


async def test_local_call_keeps_what_it_asks_for(api, clock):
    started = clock["now"]
    async with Client(local_mcp) as client:
        await client.call_tool(
            "wait_job_completion",
            {**ASKED, "api_key": "local-key"},
            raise_on_error=False,
        )
    assert set(clock["sleeps"]) == {1}
    assert clock["now"] - started == 600


async def test_hosted_schema_shows_the_bounds(serve, oauth):
    async with serve() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        async with mcp_client(http, jwt) as client:
            tools = {t.name: t for t in await client.list_tools()}
    properties = tools["wait_job_completion"].inputSchema["properties"]
    assert properties["interval"]["default"] == 5
    assert properties["timeout"]["default"] == 200
    assert "api_key" not in properties


async def test_a_slow_status_check_cannot_run_past_the_deadline(api, monkeypatch):
    """Real time: a check that would take 5 s is cut at the 1 s deadline."""

    async def slow_status(job_id, api_key=""):
        await asyncio.sleep(5)
        raise AssertionError("the deadline should have cut this check")

    monkeypatch.setattr(job_module, "_get_job_status", slow_status)
    started = time.monotonic()
    async with Client(local_mcp) as client:
        result = await client.call_tool(
            "wait_job_completion",
            {"job_id": "JOB123", "interval": 1, "timeout": 1, "api_key": "k"},
            raise_on_error=False,
        )
    assert time.monotonic() - started < 2
    assert "timed out" in result.content[0].text


async def test_the_last_wait_is_shortened_to_the_deadline(api, clock):
    """7 s does not divide 200 s: the last wait is 4 s, not 7."""
    started = clock["now"]
    async with Client(local_mcp) as client:
        await client.call_tool(
            "wait_job_completion",
            {"job_id": "JOB123", "interval": 7, "timeout": 200, "api_key": "k"},
            raise_on_error=False,
        )
    assert clock["sleeps"][-1] == 4
    assert clock["now"] - started == 200
