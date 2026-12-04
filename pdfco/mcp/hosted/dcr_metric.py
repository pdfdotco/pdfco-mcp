"""How many DCR client records the table holds, reported as a CloudWatch metric.

`/register` is unauthenticated and every call stores a record. The WAF rule,
the per-task cap and the 24-hour lifetime bound the growth; this number lets an
alarm notice abuse anyway. DynamoDB's own item count is refreshed about every
six hours and mixes every kind of record, so each task counts the client
partition itself, at startup and then hourly.

The count is written as one CloudWatch embedded metric format (EMF) line on
stdout; CloudWatch Logs turns it into the metric `PdfcoMcp/DcrClientRecords`
with no IAM permission or metric filter. Checked on stage on 2026-12-02 with a
line written the way the ECS awslogs driver writes it (no EMF header). Records
that have expired but that DynamoDB has not yet deleted are counted too, which
is close enough for an abuse alarm.
"""

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING

from pdfco.mcp.hosted.request_log import events

if TYPE_CHECKING:
    from key_value.aio.stores.dynamodb import DynamoDBStore

logger = logging.getLogger(__name__)

# The collection fastmcp's OAuthProxy stores DCR client records in.
DCR_COLLECTION = "mcp-oauth-proxy-clients"
COUNT_INTERVAL_SECONDS = 3600
NAMESPACE = "PdfcoMcp"
METRIC = "DcrClientRecords"


async def count_dcr_records(store: "DynamoDBStore") -> int:
    client = store._connected_client
    request = {
        "TableName": store._table_name,
        "KeyConditionExpression": "#c = :c",
        "ExpressionAttributeNames": {"#c": "collection"},
        "ExpressionAttributeValues": {":c": {"S": DCR_COLLECTION}},
        "Select": "COUNT",
    }
    total = 0
    while True:
        response = await client.query(**request)
        total += response["Count"]
        if "LastEvaluatedKey" not in response:
            return total
        request["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def emf_line(count: int, now_ms: int) -> str:
    return json.dumps(
        {
            "_aws": {
                "Timestamp": now_ms,
                "CloudWatchMetrics": [
                    {
                        "Namespace": NAMESPACE,
                        # One metric with no dimensions.
                        "Dimensions": [[]],
                        "Metrics": [{"Name": METRIC, "Unit": "Count"}],
                    }
                ],
            },
            METRIC: count,
        },
        separators=(",", ":"),
    )


async def report_once(store: "DynamoDBStore") -> None:
    try:
        count = await count_dcr_records(store)
    except Exception as error:
        # The next hour tries again; the server keeps serving.
        logger.warning("Could not count DCR client records: %s", type(error).__name__)
        return
    events.info(emf_line(count, int(time.time() * 1000)))


async def report_hourly(store: "DynamoDBStore") -> None:
    """Reports every hour after the startup report."""
    while True:
        await asyncio.sleep(COUNT_INTERVAL_SECONDS)
        await report_once(store)
