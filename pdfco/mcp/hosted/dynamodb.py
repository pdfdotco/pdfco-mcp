"""The DynamoDB store with strongly consistent reads.

The OAuth flow reads what the previous request just wrote: a client registered
by /register is read by /authorize, a refresh token is rotated and the next
refresh reads the new one. py-key-value-aio 0.5.0 reads with DynamoDB's default
eventually consistent GetItem, which can miss a write made a moment earlier.
Only the read changes here; it costs twice the read capacity of an eventually
consistent read. Remove this once the library offers the option.

Imported only in hosted mode, from `store.build_storage`.
"""

from datetime import datetime, timezone

from key_value.aio._utils.managed_entry import ManagedEntry
from key_value.aio.stores.dynamodb import DynamoDBStore


class ConsistentDynamoDBStore(DynamoDBStore):
    async def _get_managed_entry(
        self, *, key: str, collection: str
    ) -> ManagedEntry | None:
        # Same parsing as DynamoDBStore._get_managed_entry, plus ConsistentRead.
        response = await self._connected_client.get_item(
            TableName=self._table_name,
            Key={"collection": {"S": collection}, "key": {"S": key}},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            return None
        json_value = item.get("value", {}).get("S")
        if not json_value:
            return None
        entry: ManagedEntry = self._serialization_adapter.load_json(json_str=json_value)
        expires_at_epoch = item.get("ttl", {}).get("N")
        if expires_at_epoch:
            entry.expires_at = datetime.fromtimestamp(
                int(expires_at_epoch), tz=timezone.utc
            )
        return entry
