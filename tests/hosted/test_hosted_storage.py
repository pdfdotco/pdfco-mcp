"""S4: the state store on DynamoDB (moto, in-process), encrypted, every row with a TTL."""

import asyncio
import dataclasses
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager

import boto3
import httpx
import httpx2
import pytest
from botocore.exceptions import ClientError
from cryptography.fernet import Fernet
from key_value.aio.errors import StoreSetupError
from moto.server import ThreadedMotoServer

import pdfco.mcp.hosted.app as app_module
from pdfco.mcp.hosted.app import (
    USED_CLIENT_SECONDS,
    build_auth,
    build_hosted_server,
    build_http_app,
)
from pdfco.mcp.hosted.activation import Activation
import pdfco.mcp.hosted.dcr_metric as dcr_metric
import pdfco.mcp.hosted.request_log as request_log
from pdfco.mcp.hosted.dcr_metric import METRIC, count_dcr_records
from pdfco.mcp.hosted.dynamodb import ConsistentDynamoDBStore
from pdfco.mcp.hosted.limits import REGISTRATIONS_PER_MINUTE
from pdfco.mcp.hosted.store import UNUSED_CLIENT_SECONDS, build_storage

from .flow import BASE_URL, RESOURCE, SETTINGS, pkce_pair, register_client, sign_in
from .test_hosted_outage import initialize, refresh

CLIENTS = "mcp-oauth-proxy-clients"
REGION = "us-west-2"


@pytest.fixture(scope="module")
def dynamodb():
    """A moto DynamoDB endpoint that the store reaches through the AWS default chain."""
    server = ThreadedMotoServer(port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    env = {
        "AWS_ENDPOINT_URL_DYNAMODB": f"http://{host}:{port}",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": REGION,
    }
    with pytest.MonkeyPatch.context() as mp:
        for name, value in env.items():
            mp.setenv(name, value)
        yield boto3.client(
            "dynamodb",
            region_name=REGION,
            endpoint_url=env["AWS_ENDPOINT_URL_DYNAMODB"],
        )
    server.stop()


@pytest.fixture
def table(dynamodb) -> str:
    """A table shaped the way the infrastructure creates it."""
    name = f"mcp-state-{uuid.uuid4().hex[:8]}"
    dynamodb.create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "collection", "KeyType": "HASH"},
            {"AttributeName": "key", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "collection", "AttributeType": "S"},
            {"AttributeName": "key", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    dynamodb.update_time_to_live(
        TableName=name,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
    )
    return name


def settings_for(table: str, key: bytes | None = None):
    return dataclasses.replace(
        SETTINGS,
        dynamodb_table=table,
        storage_encryption_key=(key or Fernet.generate_key()).decode(),
    )


@pytest.fixture
def serve_store(oauth, api):
    """`async with serve_store(settings) as (http, proxy):` runs the app on a real store."""

    @asynccontextmanager
    async def _serve(settings):
        storage = build_storage(settings)
        proxy = build_auth(settings, storage.store)
        token_transport = httpx2.MockTransport(oauth.token_handler)
        original = proxy._create_upstream_oauth_client

        def create_client():
            client = original()
            client._client = httpx2.AsyncClient(transport=token_transport)
            return client

        proxy._create_upstream_oauth_client = create_client
        app = build_http_app(
            build_hosted_server(proxy, storage, Activation(everyone=True))
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url=BASE_URL
            ) as http:
                http.app = app
                yield http, proxy

    return _serve


def items(dynamodb, table: str) -> list[dict]:
    return dynamodb.scan(TableName=table)["Items"]


def ttl_of(dynamodb, table: str, collection: str, key: str) -> int:
    item = dynamodb.get_item(
        TableName=table, Key={"collection": {"S": collection}, "key": {"S": key}}
    )["Item"]
    return int(item["ttl"]["N"])


def assert_about(actual: int, expected_from_now: int):
    assert abs(actual - (time.time() + expected_from_now)) < 60


async def test_every_row_has_a_ttl_and_no_token_in_plaintext(
    serve_store, oauth, dynamodb, table
):
    flow = {}
    async with serve_store(settings_for(table)) as (http, _):
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
        assert (await initialize(http, jwt)).status_code == 200
        response = await refresh(http, flow)
        assert response.status_code == 200, response.text

    rows = items(dynamodb, table)
    collections = {row["collection"]["S"] for row in rows}
    assert {CLIENTS, "mcp-upstream-tokens", "mcp-jti-mappings"} <= collections
    assert all("ttl" in row for row in rows), [r for r in rows if "ttl" not in r]
    raw = repr(rows)
    assert "up-access-alice" not in raw and "up-refresh-alice" not in raw
    assert "key-alice" not in raw


async def test_unused_registration_lives_a_day_and_reads_do_not_extend_it(
    serve_store, dynamodb, table
):
    async with serve_store(settings_for(table)) as (http, _):
        registered = await register_client(http, "http://localhost:5555/callback")
        client_id = registered.json()["client_id"]
        first = ttl_of(dynamodb, table, CLIENTS, client_id)
        assert_about(first, UNUSED_CLIENT_SECONDS)

        _, challenge = pkce_pair()
        authorize = await http.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "http://localhost:5555/callback",
                "state": "s",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": RESOURCE,
            },
        )
        assert authorize.status_code == 302, authorize.text
    assert ttl_of(dynamodb, table, CLIENTS, client_id) == first


async def test_sign_in_and_refresh_give_the_registration_ninety_days(
    serve_store, oauth, dynamodb, table
):
    flow = {}
    async with serve_store(settings_for(table)) as (http, _):
        await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
        client_id = flow["client_id"]
        assert_about(ttl_of(dynamodb, table, CLIENTS, client_id), USED_CLIENT_SECONDS)

        # Pretend the record is about to expire; a refresh renews it.
        dynamodb.update_item(
            TableName=table,
            Key={"collection": {"S": CLIENTS}, "key": {"S": client_id}},
            UpdateExpression="SET #t = :t",
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":t": {"N": str(int(time.time()) + 600)}},
        )
        response = await refresh(http, flow)
        assert response.status_code == 200, response.text
    assert_about(ttl_of(dynamodb, table, CLIENTS, client_id), USED_CLIENT_SECONDS)


async def test_clients_that_were_never_stored_are_not_written(
    serve_store, dynamodb, table
):
    async with serve_store(settings_for(table)) as (_, proxy):
        await proxy._keep_client("https://client.example/oauth/metadata.json")
        await proxy._keep_client(SETTINGS.upstream_client_id)
    assert not [r for r in items(dynamodb, table) if r["collection"]["S"] == CLIENTS]


async def test_a_new_encryption_key_sends_users_back_to_sign_in(
    serve_store, oauth, table
):
    flow = {}
    async with serve_store(settings_for(table)) as (http, _):
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)

    async with serve_store(settings_for(table)) as (http, _):
        assert (await initialize(http, jwt)).status_code == 401
        response = await refresh(http, flow)
    # The client record no longer decrypts either, so /token does not know the
    # client. The client discards its tokens and reconnects; nothing answers 500.
    assert response.status_code == 401, response.text
    assert response.json()["error"] == "invalid_client"


async def test_a_missing_table_stops_startup(serve_store, dynamodb):
    with pytest.raises(StoreSetupError, match="does not exist"):
        async with serve_store(settings_for("no-such-table")):
            pass


async def test_registrations_over_the_limit_answer_429(serve):
    async with serve() as http:
        for _ in range(REGISTRATIONS_PER_MINUTE):
            response = await register_client(http, "http://localhost:5555/callback")
            assert response.status_code == 201, response.text
        response = await register_client(http, "http://localhost:5555/callback")
    assert response.status_code == 429, response.text
    assert int(response.headers["retry-after"]) >= 1


@pytest.fixture
def throttled(monkeypatch):
    """Every DynamoDB read fails the way a throttled table does."""

    def arm():
        async def fail(self, *, key, collection):
            raise ClientError(
                {"Error": {"Code": "ProvisionedThroughputExceededException"}},
                "GetItem",
            )

        monkeypatch.setattr(ConsistentDynamoDBStore, "_get_managed_entry", fail)

    return arm


async def test_store_errors_are_logged_and_answer_500_on_token(
    serve_store, oauth, table, throttled, caplog
):
    flow = {}
    async with serve_store(settings_for(table)) as (http, _):
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
        throttled()
        with caplog.at_level(logging.ERROR, logger="pdfco.mcp.hosted.store"):
            mcp = await initialize(http, jwt)
            token = await refresh(http, flow)

    # The library turns a failure while checking an access token into 401;
    # the client then refreshes, and /token fails with 500.
    assert mcp.status_code == 401
    assert token.status_code == 500
    logged = [
        r.getMessage() for r in caplog.records if r.name == "pdfco.mcp.hosted.store"
    ]
    assert logged and all(
        "Session store (DynamoDB) get failed: ClientError "
        "ProvisionedThroughputExceededException" in m
        for m in logged
    )


async def test_a_failed_lifetime_write_still_returns_the_tokens(
    serve, oauth, proxy, monkeypatch
):
    original = proxy._client_store.put

    async def put(*, key, value, ttl=None, **kwargs):
        if ttl == USED_CLIENT_SECONDS:
            raise RuntimeError("store down")
        return await original(key=key, value=value, ttl=ttl, **kwargs)

    monkeypatch.setattr(proxy._client_store, "put", put)
    async with serve() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        assert (await initialize(http, jwt)).status_code == 200


async def test_every_read_is_strongly_consistent(
    serve_store, oauth, table, monkeypatch
):
    reads = []
    original = ConsistentDynamoDBStore._get_managed_entry

    async def spy(self, *, key, collection):
        client = self._connected_client
        get_item = client.get_item

        async def recording_get_item(**kwargs):
            reads.append(kwargs.get("ConsistentRead"))
            return await get_item(**kwargs)

        client.get_item = recording_get_item
        try:
            return await original(self, key=key, collection=collection)
        finally:
            client.get_item = get_item

    monkeypatch.setattr(ConsistentDynamoDBStore, "_get_managed_entry", spy)
    flow = {}
    async with serve_store(settings_for(table)) as (http, _):
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
        assert (await initialize(http, jwt)).status_code == 200
        assert (await refresh(http, flow)).status_code == 200
    assert reads and all(r is True for r in reads), reads


async def test_a_slow_lifetime_write_does_not_hold_the_refresh(
    serve, oauth, proxy, monkeypatch, caplog
):
    flow = {}
    original = proxy._client_store.put

    async def put(*, key, value, ttl=None, **kwargs):
        if ttl == USED_CLIENT_SECONDS and flow:
            await asyncio.sleep(30)
        return await original(key=key, value=value, ttl=ttl, **kwargs)

    monkeypatch.setattr(app_module, "KEEP_CLIENT_SECONDS", 0.2)
    monkeypatch.setattr(proxy._client_store, "put", put)
    async with serve() as http:
        await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="pdfco.mcp.hosted.app"):
            response = await refresh(http, flow)
        elapsed = time.monotonic() - started
    assert response.status_code == 200, response.text
    assert elapsed < 2, elapsed
    assert any("Gave up extending" in r.getMessage() for r in caplog.records)


@pytest.fixture
def emitted():
    """Lines written to the hosted events logger."""
    handler = logging.Handler(logging.INFO)
    lines = []
    handler.emit = lambda record: lines.append(record.getMessage())
    level = request_log.events.level
    request_log.events.addHandler(handler)
    request_log.events.setLevel(logging.INFO)
    yield lines
    request_log.events.removeHandler(handler)
    request_log.events.setLevel(level)


def dcr_counts(lines) -> list[int]:
    return [json.loads(line)[METRIC] for line in lines if '"_aws"' in line]


async def test_only_dcr_records_are_counted(serve_store, oauth, table):
    async with serve_store(settings_for(table)) as (http, proxy):
        for _ in range(3):
            registered = await register_client(http, "http://localhost:5555/callback")
            assert registered.status_code == 201
        # A sign-in registers one more client and writes tokens, codes and
        # transactions into other collections.
        await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        backend = proxy._client_storage.key_value.key_value.key_value
        assert await count_dcr_records(backend) == 4


async def test_startup_reports_the_count_as_one_emf_line(serve_store, table, emitted):
    async with serve_store(settings_for(table)):
        pass
    [line] = [line for line in emitted if '"_aws"' in line]
    document = json.loads(line)
    [directive] = document["_aws"]["CloudWatchMetrics"]
    assert directive == {
        "Namespace": "PdfcoMcp",
        "Dimensions": [[]],
        "Metrics": [{"Name": "DcrClientRecords", "Unit": "Count"}],
    }
    assert abs(document["_aws"]["Timestamp"] - time.time() * 1000) < 60_000
    assert document[METRIC] == 0
    assert "\n" not in line


async def test_a_failed_count_is_logged_and_reports_nothing(
    serve_store, table, emitted, monkeypatch, caplog
):
    async def fail(store):
        raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "Query")

    monkeypatch.setattr(dcr_metric, "count_dcr_records", fail)
    with caplog.at_level(logging.WARNING, logger="pdfco.mcp.hosted.dcr_metric"):
        async with serve_store(settings_for(table)):
            pass
    assert dcr_counts(emitted) == []
    assert "Could not count DCR client records: ClientError" in caplog.text


def test_the_memory_store_reports_no_metric():
    assert not build_storage(SETTINGS).counts_dcr_records


async def test_the_count_repeats_every_hour(monkeypatch):
    sleeps, reports = [], []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 2:
            raise asyncio.CancelledError

    async def report(store):
        reports.append(store)

    monkeypatch.setattr(dcr_metric.asyncio, "sleep", sleep)
    monkeypatch.setattr(dcr_metric, "report_once", report)
    with pytest.raises(asyncio.CancelledError):
        await dcr_metric.report_hourly("store")
    assert sleeps == [3600, 3600, 3600]
    assert reports == ["store", "store"]
