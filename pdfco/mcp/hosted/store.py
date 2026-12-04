"""Where the OAuth proxy keeps its state: one DynamoDB table, values encrypted.

Layers, outermost first:

1. TTLClampWrapper gives every write a TTL. The library writes DCR client
   records without one; they get 24 hours here, and the proxy extends a record
   to 90 days once a sign-in through it completes (see `PdfcoOAuthProxy`).
2. FernetEncryptionWrapper encrypts each value. A value that does not decrypt
   (the key changed) reads as missing, so the user signs in again instead of
   every request failing.
3. LogStoreErrors logs a failed DynamoDB call, which the library does not
   always surface.
4. ConsistentDynamoDBStore writes one item per entry, reads with
   ConsistentRead, with the TTL in the `ttl`
   attribute. Items past their TTL read as missing before DynamoDB removes them.
"""

import logging
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, SupportsFloat, TypeVar

from cryptography.fernet import Fernet
from key_value.aio.protocols import AsyncKeyValue
from key_value.aio.stores.base import BaseStore
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.base import BaseWrapper
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from key_value.aio.wrappers.ttl_clamp import TTLClampWrapper

from pdfco.mcp.hosted.settings import HostedSettings

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# A DCR record that never completes a sign-in is gone after this.
UNUSED_CLIENT_SECONDS = 24 * 3600
# The proxy refresh-token lifetime; nothing the proxy stores outlives it.
MAX_ENTRY_SECONDS = 90 * 24 * 3600

try:
    from botocore.exceptions import BotoCoreError, ClientError

    # What the DynamoDB store raises when the table cannot be read or written.
    STORE_ERRORS: tuple[type[Exception], ...] = (BotoCoreError, ClientError)
except ImportError:  # hosted extra not installed; only the memory store works
    STORE_ERRORS = ()


class LogStoreErrors(BaseWrapper):
    """Logs a failed DynamoDB call as a session-store error, then re-raises it.

    The library swallows some of these (a failure while checking an access
    token becomes a plain 401), so this is the one place that sees all of them.
    """

    def __init__(self, key_value: AsyncKeyValue):
        self.key_value = key_value
        super().__init__()

    async def _logged(self, operation: str, call: Awaitable[_T]) -> _T:
        try:
            return await call
        except STORE_ERRORS as error:
            code = getattr(error, "response", {}).get("Error", {}).get("Code")
            logger.error(
                "Session store (DynamoDB) %s failed: %s%s",
                operation,
                type(error).__name__,
                f" {code}" if code else "",
            )
            raise

    async def get(self, key: str, *, collection: str | None = None):
        return await self._logged("get", self.key_value.get(key, collection=collection))

    async def get_many(self, keys: Sequence[str], *, collection: str | None = None):
        return await self._logged(
            "get", self.key_value.get_many(keys, collection=collection)
        )

    async def ttl(self, key: str, *, collection: str | None = None):
        return await self._logged("get", self.key_value.ttl(key, collection=collection))

    async def ttl_many(self, keys: Sequence[str], *, collection: str | None = None):
        return await self._logged(
            "get", self.key_value.ttl_many(keys, collection=collection)
        )

    async def put(
        self,
        key: str,
        value: Mapping[str, Any],
        *,
        collection: str | None = None,
        ttl: SupportsFloat | None = None,
    ) -> None:
        await self._logged(
            "put", self.key_value.put(key, value, collection=collection, ttl=ttl)
        )

    async def put_many(
        self,
        keys: Sequence[str],
        values: Sequence[Mapping[str, Any]],
        *,
        collection: str | None = None,
        ttl: SupportsFloat | None = None,
    ) -> None:
        await self._logged(
            "put",
            self.key_value.put_many(keys, values, collection=collection, ttl=ttl),
        )

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        return await self._logged(
            "delete", self.key_value.delete(key, collection=collection)
        )

    async def delete_many(
        self, keys: Sequence[str], *, collection: str | None = None
    ) -> int:
        return await self._logged(
            "delete", self.key_value.delete_many(keys, collection=collection)
        )


@dataclass
class Storage:
    """The store the proxy uses, and the backend whose lifecycle the server runs."""

    store: AsyncKeyValue
    backend: BaseStore
    # Only a DynamoDB backend reports the DCR record metric (dcr_metric).
    counts_dcr_records: bool = False


def _clamped(store: AsyncKeyValue) -> AsyncKeyValue:
    return TTLClampWrapper(
        store,
        min_ttl=1,
        max_ttl=MAX_ENTRY_SECONDS,
        missing_ttl=UNUSED_CLIENT_SECONDS,
    )


def build_storage(settings: HostedSettings) -> Storage:
    if settings.dynamodb_table is None:
        backend = MemoryStore()
        return Storage(store=_clamped(backend), backend=backend)

    try:
        from pdfco.mcp.hosted.dynamodb import ConsistentDynamoDBStore
    except ImportError as error:
        raise RuntimeError(
            "Hosted mode stores sessions in DynamoDB. Install pdfco-mcp[hosted]."
        ) from error

    # The table, its key schema and TTL are created by the infrastructure; the
    # server only checks that the table exists when it starts.
    backend = ConsistentDynamoDBStore(
        table_name=settings.dynamodb_table, auto_create=False
    )
    encrypted = FernetEncryptionWrapper(
        LogStoreErrors(backend),
        fernet=Fernet(settings.storage_encryption_key),
        raise_on_decryption_error=False,
    )
    return Storage(store=_clamped(encrypted), backend=backend, counts_dcr_records=True)
