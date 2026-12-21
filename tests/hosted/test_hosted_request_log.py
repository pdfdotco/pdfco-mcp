"""S5c: one JSON line per HTTP request and per tool call, nothing sensitive."""

import base64
import json
import logging
import sys

import pytest

import pdfco.mcp as entry
import pdfco.mcp.hosted.request_log as request_log
from pdfco.mcp.hosted.activation import Activation

from .flow import mcp_client, register_client, sign_in
from .test_hosted_outage import refresh
from .test_hosted_startup import ENV

FILE_URL = "https://files.example/secret-report.pdf"


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def events():
    """Parsed event lines, read straight from the events logger."""
    handler = Collect()
    logger = request_log.events
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    lines = []
    yield (
        lambda: lines
        or lines.extend(json.loads(r.getMessage()) for r in handler.records)
        or lines
    )
    logger.removeHandler(handler)
    logger.setLevel(level)


@pytest.fixture
def everything():
    """Every log record at INFO and above, from any logger."""
    handler = Collect()
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    levels = (root.level, request_log.events.level, httpx_logger.level)
    # The levels `pdfco-mcp hosted` runs with (configure_logging). Without the
    # httpx line, httpx logs every request URL, query string included.
    root.setLevel(logging.INFO)
    request_log.events.setLevel(logging.INFO)
    httpx_logger.setLevel(logging.WARNING)
    root.addHandler(handler)
    request_log.events.addHandler(handler)
    yield handler.records
    root.removeHandler(handler)
    request_log.events.removeHandler(handler)
    root.setLevel(levels[0])
    request_log.events.setLevel(levels[1])
    httpx_logger.setLevel(levels[2])


async def sign_in_and_call(http, oauth, flow, headers=None):
    jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
    async with mcp_client(http, jwt) as client:
        if headers:
            client.transport.headers = headers
        return await client.call_tool(
            "pdf_info_reader", {"url": FILE_URL}, raise_on_error=False
        )


async def test_each_request_and_tool_call_is_one_line(serve, oauth, events):
    async with serve() as http:
        await sign_in_and_call(http, oauth, {})
    lines = events()
    http_lines = [line for line in lines if line["event"] == "http"]
    tool_lines = [line for line in lines if line["event"] == "tool_call"]

    assert {"/register", "/authorize", "/auth/callback", "/token", "/mcp"} <= {
        line["path"] for line in http_lines
    }
    for line in http_lines:
        assert set(line) == {
            "event",
            "request_id",
            "client_ip",
            "method",
            "path",
            "status",
            "duration_ms",
        }
        assert "?" not in line["path"]

    [tool] = tool_lines
    assert tool["tool"] == "pdf_info_reader"
    assert tool["user_id"] == "101"
    assert tool["outcome"] == "ok"
    assert set(tool) == {
        "event",
        "request_id",
        "tool",
        "user_id",
        "duration_ms",
        "outcome",
    }
    mcp_ids = {line["request_id"] for line in http_lines if line["path"] == "/mcp"}
    assert tool["request_id"] in mcp_ids


async def test_forwarded_address_and_trace_id_are_used(serve, events):
    async with serve() as http:
        await http.get(
            "/healthz",
            headers={
                # The first entry is whatever the client sent; the ALB
                # appends the address it saw.
                "X-Forwarded-For": "198.51.100.66, 203.0.113.7",
                "X-Amzn-Trace-Id": "Root=1-abc",
            },
        )
    [line] = [line for line in events() if line["path"] == "/healthz"]
    assert line["client_ip"] == "203.0.113.7"
    assert line["request_id"] == "Root=1-abc"
    assert line["status"] == 200


@pytest.mark.parametrize("activation", [Activation()])
async def test_a_refused_call_is_logged_as_an_error(serve, oauth, events, activation):
    async with serve() as http:
        await sign_in_and_call(http, oauth, {})
    [tool] = [line for line in events() if line["event"] == "tool_call"]
    assert tool["outcome"] == "error"
    assert tool["user_id"] == "101"


async def test_nothing_sensitive_reaches_any_log(serve, oauth, everything):
    flow = {}
    async with serve() as http:
        await sign_in_and_call(http, oauth, flow)
        response = await refresh(http, flow)
        assert response.status_code == 200
    text = "\n".join(r.getMessage() for r in everything)
    assert text, "nothing was logged"
    secrets = [
        "up-access-alice",
        "up-refresh-alice",
        "key-alice",
        FILE_URL,
        flow["token"]["access_token"],
        flow["token"]["refresh_token"],
        response.json()["access_token"],
        response.json()["refresh_token"],
    ]
    for secret in secrets:
        assert secret not in text, secret
    assert "code=" not in text and "state=" not in text


# Not a URL, so the server does not try to fetch a CIMD document for it.
UNKNOWN_CLIENT = "unregistered-client"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


def b64url(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def refusals(lines):
    return [line for line in lines if line["event"] == "token_refused"]


async def test_a_refused_token_request_logs_the_reason_and_its_shape(
    serve, events, everything
):
    form = {
        "grant_type": "authorization_code",
        "code": "secret-code-123",
        "code_verifier": "secret-verifier-456",
        "redirect_uri": "https://client.example/callback",
        "client_id": UNKNOWN_CLIENT,
    }
    async with serve() as http:
        response = await http.post(
            "/token", data=form, headers={"X-Amzn-Trace-Id": "Root=1-tok"}
        )
    assert response.status_code == 401
    [line] = refusals(events())
    assert line == {
        "event": "token_refused",
        "request_id": "Root=1-tok",
        "status": 401,
        "error": response.json()["error"],
        "error_description": response.json()["error_description"],
        "authorization_scheme": None,
        "content_type": "form",
        "form_keys": sorted(form),
        "unexpected_field_count": 0,
        "grant_type": "authorization_code",
        "client_id": UNKNOWN_CLIENT,
        "client_assertion_type": None,
        "assertion": None,
    }
    text = "\n".join(r.getMessage() for r in everything)
    for secret in ("secret-code-123", "secret-verifier-456"):
        assert secret not in text, secret


async def test_only_the_assertion_header_is_logged(serve, events, everything):
    header = {"alg": "RS256", "kid": "key-1", "typ": "JWT"}
    payload = {"iss": UNKNOWN_CLIENT, "sub": UNKNOWN_CLIENT, "jti": "secret-jti-789"}
    assertion = f"{b64url(header)}.{b64url(payload)}.secret-signature"
    async with serve() as http:
        response = await http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": "secret-code-123",
                "client_id": UNKNOWN_CLIENT,
                "client_assertion_type": ASSERTION_TYPE,
                "client_assertion": assertion,
            },
            headers={"Authorization": "Basic secret-basic-credentials"},
        )
    assert response.status_code == 401
    [line] = refusals(events())
    assert line["assertion"] == header
    assert line["client_assertion_type"] == ASSERTION_TYPE
    assert line["authorization_scheme"] == "Basic"
    text = "\n".join(r.getMessage() for r in everything)
    for secret in ("secret-jti-789", "secret-signature", "secret-basic-credentials"):
        assert secret not in text, secret


async def test_a_malformed_assertion_is_logged_without_its_header(serve, events):
    async with serve() as http:
        await http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "client_assertion_type": ASSERTION_TYPE,
                "client_assertion": "not-a-jwt",
            },
        )
    [line] = refusals(events())
    assert line["assertion"] is None
    assert line["status"] >= 400


@pytest.mark.parametrize(
    ("authorization", "logged"),
    [
        ("rawsecret-credential", "unrecognized"),
        ("Digest rawsecret-credential", "unrecognized"),
        ("bearer rawsecret-credential", "Bearer"),
        ("Basic ", "unrecognized"),
    ],
)
async def test_only_a_known_authorization_scheme_is_logged(
    serve, events, everything, authorization, logged
):
    async with serve() as http:
        await http.post(
            "/token",
            data={"grant_type": "authorization_code"},
            headers={"Authorization": authorization},
        )
    [line] = refusals(events())
    assert line["authorization_scheme"] == logged
    text = "\n".join(r.getMessage() for r in everything)
    assert "rawsecret-credential" not in text


async def test_a_body_that_is_not_a_form_is_not_parsed(serve, events, everything):
    async with serve() as http:
        await http.post(
            "/token",
            content=b'{"secret-field-name": "secret-value"}',
            headers={"Content-Type": "application/json"},
        )
    [line] = refusals(events())
    assert line["content_type"] == "json"
    assert line["form_keys"] is None
    assert line["grant_type"] is None
    text = "\n".join(r.getMessage() for r in everything)
    assert "secret-field-name" not in text and "secret-value" not in text


async def test_unexpected_names_and_values_stay_out_of_the_line(
    serve, events, everything
):
    header = {"alg": "secret-alg", "kid": "secret kid with spaces", "typ": "x"}
    async with serve() as http:
        await http.post(
            "/token",
            data={
                "grant_type": "secret-grant",
                "client_assertion_type": "secret-assertion-type",
                "client_assertion": f"{b64url(header)}.e30.sig",
                "secret-field-name": "secret-value",
            },
        )
    [line] = refusals(events())
    assert line["form_keys"] == [
        "client_assertion",
        "client_assertion_type",
        "grant_type",
    ]
    assert line["unexpected_field_count"] == 1
    assert line["grant_type"] == "unrecognized"
    assert line["client_assertion_type"] == "unrecognized"
    assert line["assertion"] == {
        "alg": "unrecognized",
        "kid": "unrecognized",
        "typ": "unrecognized",
    }
    text = "\n".join(r.getMessage() for r in everything)
    for secret in (
        "secret-grant",
        "secret-assertion-type",
        "secret-field-name",
        "secret-value",
        "secret-alg",
        "secret kid",
    ):
        assert secret not in text, secret


async def test_header_values_are_recognized_in_any_case(serve, events):
    header = {"alg": "rs256", "kid": "key-1", "typ": "jwt"}
    async with serve() as http:
        await http.post(
            "/token",
            data={"client_assertion": f"{b64url(header)}.e30.sig"},
            headers={
                "Content-Type": "Application/X-WWW-Form-Urlencoded; charset=utf-8"
            },
        )
    [line] = refusals(events())
    assert line["content_type"] == "form"
    assert line["assertion"] == {"alg": "RS256", "kid": "key-1", "typ": "JWT"}


async def test_an_unknown_content_type_is_not_named(serve, events, everything):
    async with serve() as http:
        await http.post(
            "/token",
            content=b"secret-body",
            headers={"Content-Type": "application/x-secret-type"},
        )
    [line] = refusals(events())
    assert line["content_type"] == "unrecognized"
    text = "\n".join(r.getMessage() for r in everything)
    assert "x-secret-type" not in text and "secret-body" not in text


async def test_a_successful_sign_in_logs_no_refusal(serve, oauth, events):
    flow = {}
    async with serve() as http:
        await sign_in_and_call(http, oauth, flow)
        response = await refresh(http, flow)
        assert response.status_code == 200
    assert refusals(events()) == []


def test_hosted_command_logs_json_and_turns_off_the_access_log(monkeypatch):
    import uvicorn

    calls, configured = [], []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(request_log, "configure_logging", lambda: configured.append(1))
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("X_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["pdfco-mcp", "hosted", "9000"])
    entry.main()
    assert configured == [1]
    assert calls[0]["access_log"] is False


def test_configure_logging_keeps_httpx_quiet(monkeypatch):
    events_logger = request_log.events
    saved = (
        list(events_logger.handlers),
        events_logger.level,
        events_logger.propagate,
        logging.getLogger("httpx").level,
        list(logging.getLogger().handlers),
        logging.getLogger().level,
    )
    try:
        request_log.configure_logging()
        # Set on the httpx logger itself, so a later root level cannot undo it.
        assert logging.getLogger("httpx").level == logging.WARNING
        assert events_logger.propagate is False
    finally:
        events_logger.handlers[:] = saved[0]
        events_logger.setLevel(saved[1])
        events_logger.propagate = saved[2]
        logging.getLogger("httpx").setLevel(saved[3])
        logging.getLogger().handlers[:] = saved[4]
        logging.getLogger().setLevel(saved[5])


@pytest.mark.parametrize(
    ("description", "logged"),
    [
        ("incorrect code_verifier", "incorrect code_verifier"),
        (
            "Invalid client_assertion_type: expected "
            "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "Invalid client_assertion_type: expected "
            "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        ),
        (
            "Invalid client assertion: Assertion replay detected: jti secret-jti already used",
            "Invalid client assertion: Assertion replay detected: jti … already used",
        ),
        (
            "Invalid client assertion: No matching key found for kid=secret-kid in JWKS",
            "Invalid client assertion: No matching key found for kid=… in JWKS",
        ),
        (
            "Invalid client assertion: Unsupported assertion algorithm: 'secret-alg'",
            "Invalid client assertion: Unsupported assertion algorithm: …",
        ),
        (
            ": Input tag 'secret-grant' found using 'grant_type' does not match any of "
            "the expected tags: 'authorization_code', 'refresh_token'",
            ": Input tag '…' found using 'grant_type' does not match any of the expected tags",
        ),
        (
            "authorization_code.code: Field required\n"
            "authorization_code.redirect_uri: Input should be a valid URL, "
            "relative URL without a base",
            "authorization_code.code: Field required\n"
            "authorization_code.redirect_uri: Input should be a valid URL, "
            "relative URL without a base",
        ),
        (
            "Client was not registered with grant type refresh_token",
            "Client was not registered with grant type …",
        ),
        ("A message added in a later release: secret-value", "unrecognized"),
        ("authorization_code.code: Value error, secret-value", "unrecognized"),
        (["not", "a", "string"], "unrecognized"),
        (None, None),
    ],
)
def test_only_known_error_descriptions_are_logged_and_request_values_are_masked(
    description, logged
):
    assert request_log._known_description(description) == logged


async def test_an_invalid_grant_type_is_not_repeated_in_the_line(serve, events):
    async with serve() as http:
        registered = await register_client(http, "http://localhost:3000/callback")
        client_id = registered.json()["client_id"]
        response = await http.post(
            "/token",
            data={"grant_type": "secret-grant", "client_id": client_id},
        )
    assert response.status_code == 400
    [line] = refusals(events())
    # The SDK's message differs between releases; the exact masking is
    # checked in the unit test above.
    assert "secret-grant" not in json.dumps(line)
