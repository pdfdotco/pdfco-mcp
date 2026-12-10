from contextlib import asynccontextmanager
from fastmcp.server.dependencies import get_access_token
from httpx import AsyncClient, Timeout
import os
import sys
from typing import AsyncGenerator
import importlib.metadata

DEFAULT_API_URL = "https://api.pdf.co"
# Longer than the PDF.co gateway takes to answer a synchronous call: it cuts the
# backend call at 35 seconds and answers 408, its own write limit is 75 seconds
# and the load balancer's idle timeout 80. With 90 seconds the gateway always
# answers first, instead of this client giving up on a request the backend is
# still running. httpx's default of 5 seconds cut ordinary conversions short.
API_TIMEOUT = Timeout(90.0, connect=10.0)
X_API_KEY = os.getenv("X_API_KEY")

__version__ = importlib.metadata.version("pdfco-mcp")
print(f"pdfco-mcp version: {__version__}", file=sys.stderr)


def in_hosted_session() -> bool:
    """True while serving a request of an authenticated hosted user."""
    return get_access_token() is not None


def _hosted_api_key() -> str | None:
    """The API key of the authenticated hosted user, or None outside hosted mode.

    In hosted mode the key is only ever the one userinfo returned for this
    request's token. A tool argument or X_API_KEY must never stand in for it,
    because either would let one user act with another user's key.
    """
    access_token = get_access_token()
    if access_token is None:
        return None
    key = access_token.claims.get("api_key")
    if not key:
        raise ValueError(
            "The PDF.co account did not return an API key for this session. "
            "Disconnect and reconnect the PDF.co connector."
        )
    return key


def api_url() -> str:
    """The PDF.co API base URL: `PDFCO_MCP_API_URL`, or api.pdf.co when unset.

    Hosted mode refuses to start without the variable (hosted/settings.py), so a
    Stage server cannot fall back to the production API.
    """
    return (os.getenv("PDFCO_MCP_API_URL") or DEFAULT_API_URL).rstrip("/")


@asynccontextmanager
async def PDFCoClient(api_key: str | None = None) -> AsyncGenerator[AsyncClient, None]:
    user_agent = f"pdfco-mcp/{__version__}"
    hosted_key = _hosted_api_key()
    if hosted_key is not None:
        x_api_key = hosted_key
        user_agent += " (hosted)"
    else:
        # Use provided API key, fall back to environment variable
        x_api_key = api_key or X_API_KEY

    if not x_api_key:
        raise ValueError("""API key is required. Please provide an API key as a parameter or set X_API_KEY in the environment variables.
        
        To get the API key:
        1. Sign up at https://pdf.co
        2. Get the API key from the dashboard
        3. Either set it as an environment variable or provide it as a parameter
        
        Environment variable setup example (.cursor/mcp.json):
        ```json
        {
            "mcpServers": {
                "pdfco": {
                    "command": "uvx",
                    "args": [
                        "pdfco-mcp"
                    ],
                    "env": {
                        "X_API_KEY": "YOUR_API_KEY"
                    }
                }
            }
        }
        ```
        
        Or provide the API key as a parameter when calling the tool.
        """)

    client = AsyncClient(
        base_url=api_url(),
        timeout=API_TIMEOUT,
        headers={
            "x-api-key": x_api_key,
            "User-Agent": user_agent,
        },
    )
    try:
        yield client
    finally:
        await client.aclose()
