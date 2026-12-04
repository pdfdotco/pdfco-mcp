import sys
from pdfco.mcp.server import mcp
from pdfco.mcp.tools.apis import (
    conversion,
    job,
    file,
    modification,
    form,
    search,
    searchable,
    security,
    document,
    extraction,
    editing,
)


def run_hosted(port: int):
    # Imported here so local stdio use never loads the hosted modules.
    import uvicorn

    from pdfco.mcp.hosted.app import build_hosted_app
    from pdfco.mcp.hosted.request_log import configure_logging
    from pdfco.mcp.hosted.settings import HostedSettings

    configure_logging()
    app = build_hosted_app(HostedSettings.from_env())
    # The access log prints query strings, which carry OAuth codes; the
    # hosted request log replaces it.
    uvicorn.run(app, host="0.0.0.0", port=port, access_log=False)


# Removed in 0.1.1: these served every tool without authentication, on the
# operator's X_API_KEY, and let callers upload files from the server machine.
REMOVED_TRANSPORTS = ("sse", "streamable-http")
REMOVED_TRANSPORT_MESSAGE = (
    "The {transport} transport was removed in pdfco-mcp 0.1.1 because it served "
    "every tool to anyone who could reach the port, without authentication. "
    "Run pdfco-mcp with no arguments to use it locally over stdio, or connect "
    "to the hosted PDF.co MCP server for remote access."
)


def main():
    args = sys.argv[1:]
    transport = args[0] if args else "stdio"
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport in REMOVED_TRANSPORTS:
        sys.exit(REMOVED_TRANSPORT_MESSAGE.format(transport=transport))
    elif transport == "hosted":
        run_hosted(int(args[1]) if len(args) > 1 else 8000)
    else:
        raise ValueError(f"Invalid transport: {transport}")


if __name__ == "__main__":
    main()
