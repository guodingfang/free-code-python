import json
import logging
import os
from typing import Any, cast

from mcp.server.fastmcp import Context, FastMCP

from free_agent.clients.java import JavaToolClient
from free_agent.config import get_settings

logger = logging.getLogger(__name__)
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


def _token(ctx: Context[Any, Any, Any] | None = None) -> str:
    if ctx is not None:
        try:
            request = ctx.request_context.request
            header = request.headers.get("authorization") if request is not None else None
            if header:
                return cast(str, header)
        except Exception:  # noqa: BLE001
            logger.debug("MCP request context has no Authorization header")
    token = os.getenv("FREE_AGENT_MCP_TOKEN", "")
    if not token:
        raise RuntimeError("MCP 请求缺少 Authorization，且 FREE_AGENT_MCP_TOKEN 未配置")
    return f"Bearer {token}" if not token.startswith("Bearer ") else token


def _client() -> JavaToolClient:
    return JavaToolClient(
        base_url=settings.java_base_url,
        timeout_seconds=settings.java_timeout_seconds,
    )


@mcp.tool()
async def search_knowledge(
    query: str, page: int = 1, page_size: int = 12, ctx: Context[Any, Any, Any] | None = None
) -> str:
    """检索知识库文档切块，返回引用和摘要。"""
    client = _client()
    try:
        data = await client.search_knowledge(query, _token(ctx), page=page, page_size=page_size)
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def get_page(page_id: str, ctx: Context[Any, Any, Any] | None = None) -> str:
    """按 pageId 查询页面 Schema 摘要。"""
    client = _client()
    try:
        data = await client.get_page(page_id, _token(ctx))
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def list_components(
    keyword: str = "", page: int = 1, page_size: int = 20, ctx: Context[Any, Any, Any] | None = None
) -> str:
    """查询组件能力目录。"""
    client = _client()
    try:
        data = await client.list_components(
            _token(ctx), keyword=keyword or None, page=page, page_size=page_size
        )
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def list_metrics(
    page: int = 1, page_size: int = 50, ctx: Context[Any, Any, Any] | None = None
) -> str:
    """查询指标管理中的指标定义。"""
    client = _client()
    try:
        data = await client.list_metrics(_token(ctx), page=page, page_size=page_size)
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


@mcp.tool()
async def list_materials(
    keyword: str = "", module_id: str = "", page: int = 1, page_size: int = 50,
    ctx: Context[Any, Any, Any] | None = None,
) -> str:
    """查询平台物料库中的图片 / 图标 / JSON 素材。"""
    client = _client()
    try:
        data = await client.list_materials(
            _token(ctx), keyword=keyword or None, module_id=module_id or None,
            page=page, page_size=page_size
        )
        return json.dumps(data, ensure_ascii=False)
    finally:
        await client.aclose()


def main() -> None:
    transport: Any = os.getenv("FREE_AGENT_MCP_TRANSPORT", "stdio")
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
