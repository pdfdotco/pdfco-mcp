"""Who may run tools on the hosted server: the activation control.

The hosted server deploys closed and is opened by `PDFCO_MCP_ALLOWED_USERS`,
read once at startup:

- unset, empty or not readable: closed to everyone
- `*`: open to everyone
- a comma-separated list of PDF.co user ids: open to those users only

The value is read strictly because it exists for testing with chosen accounts
and for closing the service quickly: anything that is not exactly `*` or a list
of numeric ids keeps the service closed.

A closed user still signs in and sees the tool list; a tool call ends with an
error before the tool runs, so nothing reaches api.pdf.co and no credits are
used. It is a tool error rather than an HTTP 403 because MCP clients treat a
403 as an authorization problem (re-authorization or a failed connection),
while a tool error reaches the user as a readable message.
"""

import logging
from dataclasses import dataclass

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

logger = logging.getLogger(__name__)

EVERYONE = "*"
NOT_OPEN = (
    "The hosted PDF.co connector is not open yet. This tool did not run and no "
    "credits were used."
)


@dataclass(frozen=True)
class Activation:
    everyone: bool = False
    user_ids: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, raw: str | None) -> "Activation":
        value = (raw or "").strip()
        if value == EVERYONE:
            return cls(everyone=True)
        if not value:
            return cls()
        ids = [part.strip() for part in value.split(",")]
        if all(part.isdigit() for part in ids):
            return cls(user_ids=frozenset(ids))
        logger.warning(
            "PDFCO_MCP_ALLOWED_USERS is neither '*' nor a list of user ids; "
            "the hosted server stays closed"
        )
        return cls()

    def allows(self, user_id: str | None) -> bool:
        return self.everyone or (user_id is not None and user_id in self.user_ids)

    def describe(self) -> str:
        if self.everyone:
            return "open to everyone"
        if self.user_ids:
            return f"open to {len(self.user_ids)} listed users"
        return "closed"


class ActivationMiddleware(Middleware):
    """Refuses tool calls from users the activation control does not admit."""

    def __init__(self, activation: Activation):
        self.activation = activation

    async def on_call_tool(self, context, call_next):
        token = get_access_token()
        user_id = token.claims.get("sub") if token is not None else None
        if not self.activation.allows(user_id):
            raise ToolError(NOT_OPEN)
        return await call_next(context)
