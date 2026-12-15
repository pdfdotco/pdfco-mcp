from fastmcp import FastMCP

mcp = FastMCP("pdfco")

# Tool annotations (MCP ToolAnnotations). Every hint is set explicitly, because
# the spec defaults destructiveHint and openWorldHint to true and the ChatGPT
# directory asks for explicit values.
#
# destructiveHint: no tool deletes or overwrites user data; write tools only add
# new files to PDF.co temporary storage.
# openWorldHint: tools that take a file URL fetch it from any host, so they are
# open-world. Job status tools and upload_file stay within the user's PDF.co
# account.
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
ADDITIVE_WRITE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "openWorldHint": True,
}
READ_ONLY_CLOSED = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "openWorldHint": False,
}
ADDITIVE_WRITE_CLOSED = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "openWorldHint": False,
}


def tool(*, title: str, hints: dict, **kwargs):
    """Register a tool with its display name in both places MCP clients read it.

    The 2025-06 spec moved the display name to the tool's top-level ``title``;
    older clients and the Claude directory still read ``annotations.title``.
    """
    return mcp.tool(title=title, annotations={**hints, "title": title}, **kwargs)
