from fastmcp import Client

from pdfco.mcp import mcp

READ_ONLY_TOOLS = {
    "get_job_check",
    "wait_job_completion",
    "pdf_info_reader",
    "read_pdf_forms_info",
    "find_text",
}


async def list_tools():
    async with Client(mcp) as client:
        return await client.list_tools()


async def test_every_tool_has_a_title_and_a_read_only_hint():
    tools = await list_tools()
    assert len(tools) == 41
    for tool in tools:
        assert tool.title, tool.name
        assert tool.annotations is not None, tool.name
        assert tool.annotations.read_only_hint is not None, tool.name


async def test_read_only_tools_return_data_without_creating_files():
    tools = await list_tools()
    read_only = {t.name for t in tools if t.annotations.read_only_hint}
    assert read_only == READ_ONLY_TOOLS


async def test_write_tools_are_additive_not_destructive():
    tools = await list_tools()
    for tool in tools:
        if not tool.annotations.read_only_hint:
            assert tool.annotations.destructive_hint is False, tool.name


CLOSED_WORLD_TOOLS = {"get_job_check", "wait_job_completion", "upload_file"}


async def test_every_hint_is_explicit():
    for tool in await list_tools():
        a = tool.annotations
        for hint in (a.read_only_hint, a.destructive_hint, a.open_world_hint):
            assert isinstance(hint, bool), tool.name


async def test_only_tools_that_stay_in_the_account_are_closed_world():
    tools = await list_tools()
    closed = {t.name for t in tools if t.annotations.open_world_hint is False}
    assert closed == CLOSED_WORLD_TOOLS


async def test_the_display_name_is_also_an_annotation():
    for tool in await list_tools():
        assert tool.annotations.title == tool.title, tool.name


async def test_no_description_points_to_upload_file():
    # upload_file is not offered on the hosted server, so no other tool may
    # tell the model to use it.
    for tool in await list_tools():
        if tool.name == "upload_file":
            continue
        assert "upload_file" not in str(tool.model_dump()), tool.name
