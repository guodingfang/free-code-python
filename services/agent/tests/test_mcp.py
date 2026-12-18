import pytest

from free_agent.mcp_server import mcp


@pytest.mark.asyncio
async def test_mcp_exposes_read_only_tools() -> None:
    tools = await mcp.list_tools()
    names = {tool.name for tool in tools}
    assert {
        "search_knowledge",
        "get_page",
        "list_components",
        "list_metrics",
        "list_materials",
    } <= names
    assert "create_page" not in names
    assert "publish_page" not in names
