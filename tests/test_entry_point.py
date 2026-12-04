import sys

import pytest

import pdfco.mcp as entry


@pytest.fixture
def run(monkeypatch):
    """Capture the arguments main() passes to FastMCP.run instead of starting a server."""
    calls = []
    monkeypatch.setattr(entry.mcp, "run", lambda **kwargs: calls.append(kwargs))
    return calls


def invoke(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["pdfco-mcp", *argv])
    entry.main()


def test_no_arguments_runs_stdio(monkeypatch, run):
    invoke(monkeypatch)
    assert run == [{"transport": "stdio"}]


@pytest.mark.parametrize(
    "argv",
    [
        ("sse",),
        ("sse", "8000"),
        ("streamable-http", "8000"),
        ("streamable-http", "8000", "/pdf"),
    ],
)
def test_removed_network_transports_exit_without_starting_a_server(
    monkeypatch, run, argv
):
    with pytest.raises(SystemExit) as exited:
        invoke(monkeypatch, *argv)
    message = str(exited.value.code)
    assert f"The {argv[0]} transport was removed in pdfco-mcp 0.1.1" in message
    assert "without authentication" in message
    assert run == []


def test_unknown_transport_is_rejected(monkeypatch, run):
    with pytest.raises(ValueError, match="Invalid transport: websocket"):
        invoke(monkeypatch, "websocket", "8000")
    assert run == []
