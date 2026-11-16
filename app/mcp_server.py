import json
import os
from typing import Any

from mcp.server.fastmcp import FastMCP

from app.clients.java import JavaToolClient
from app.config import get_settings

settings = get_settings()
mcp = FastMCP(
    "free-code",
    instructions=(
        "FreeCode Java 能力 MCP Server。当前只暴露只读工具；"
        "写页面必须由 FastAPI Agent 的人工确认流程完成。"
    ),
    host=os.getenv("FREE_AGENT_MCP_HOST", "127.0.0.1"),
    port=int(os.getenv("FREE_AGENT_MCP_PORT", "8090")),
)


def _token() -> str:
    token = os.getenv("FREE_AGENT_MCP_TOKEN", "")
    if not token:
        raise RuntimeError("FREE_AGENT_MCP_TOKEN 未配置")
    return f"Bearer {token}" if not token.startswith("Bearer ") else token


def _client() -> JavaToolClient:
    return JavaToolClient(
        base_url=settings.java_base_url,
        timeout_seconds=settings.java_timeout_seconds,
    )


@mcp.tool()
async def search_knowledge(query: str, page: int = 1, page_size: int = 12) -> str:
    """检索知识库文档切块，返回引用和摘要。"""
    client = _client()
    try:
        data = await client.search_knowledge(query, _token(), page=page, page_size=page_size)
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def get_page(page_id: str) -> str:
    """按 pageId 查询页面 Schema 摘要。"""
    client = _client()
    try:
        data = await client.get_page(page_id, _token())
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def list_components(keyword: str = "", page: int = 1, page_size: int = 20) -> str:
    """查询组件能力目录。"""
    client = _client()
    try:
        data = await client.list_components(
            _token(), keyword=keyword or None, page=page, page_size=page_size
        )
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def list_metrics(page: int = 1, page_size: int = 50) -> str:
    """查询指标管理中的指标定义。"""
    client = _client()
    try:
        data = await client.list_metrics(_token(), page=page, page_size=page_size)
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


def main() -> None:
    transport: Any = os.getenv("FREE_AGENT_MCP_TRANSPORT", "stdio")
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
