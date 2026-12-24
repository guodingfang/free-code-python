import json

import httpx
import pytest

from free_agent.agent.progress import progress_scope
from free_agent.clients.java import JavaToolClient, JavaToolError, _SseProgress


@pytest.mark.asyncio
async def test_search_forwards_authorization_and_unwraps_r() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer user-token"
        assert request.url.path == "/api/knowledge/search"
        return httpx.Response(200, json={"code": 0, "data": {"list": [{"id": "1"}], "total": 1}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)

    data = await client.search_knowledge("营收", "Bearer user-token")

    assert data["total"] == 1
    assert data["list"][0]["id"] == "1"
    await client.aclose()


@pytest.mark.asyncio
async def test_java_business_error_is_raised() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 1003, "message": "无权限"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)

    with pytest.raises(JavaToolError) as exc:
        await client.get_page("1", "Bearer user-token")

    assert exc.value.code == 1003
    await client.aclose()


@pytest.mark.asyncio
async def test_list_materials_forwards_keyword_and_module() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/materials/list"
        assert request.headers["Authorization"] == "Bearer user-token"
        payload = json.loads(request.content)
        assert payload["keyword"] == "天气"
        assert payload["moduleId"] == "10"
        return httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)

    data = await client.list_materials(
        "Bearer user-token", keyword="天气", module_id="10"
    )

    assert data["total"] == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_generate_page_reports_upstream_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生成期间把 free-ai 的 reasoning / delta 转成 tool.progress，最终结果仍以 done 为准。"""
    monkeypatch.setattr(_SseProgress, "FLUSH_INTERVAL_SECONDS", 0)
    sse = (
        'event: meta\ndata: {"messageId":"m1"}\n\n'
        'event: reasoning\ndata: {"content":"先想一下布局"}\n\n'
        'event: delta\ndata: {"content":"{\\"elements\\":[]}"}\n\n'
        'event: done\ndata: {"code":0,"result":{"schema":{"elements":[]},"validated":true}}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/ai/page/generate"
        return httpx.Response(
            200,
            content=sse.encode("utf-8"),
            headers={"content-type": "text/event-stream"},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)
    events: list[dict[str, object]] = []
    with progress_scope(events.append):
        result = await client.generate_page("plan-1", "Bearer user-token")

    assert result["schema"] == {"elements": []}
    assert [event["phase"] for event in events] == ["reasoning", "content"]
    assert events[0]["type"] == "tool.progress"
    assert events[0]["tool"] == "generate_page"
    assert int(str(events[0]["reasoningChars"])) > 0
    assert int(str(events[1]["contentChars"])) > 0
    assert "elements" in str(events[1]["preview"])
    await client.aclose()


@pytest.mark.asyncio
async def test_progress_is_optional_without_a_sink() -> None:
    """非流式 run / 直接调用没有进度回调时，生成仍然正常返回。"""
    sse = (
        'event: delta\ndata: {"content":"x"}\n\n'
        'event: done\ndata: {"code":0,"result":{"schema":{"elements":[]}}}\n\n'
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=sse.encode("utf-8"),
            headers={"content-type": "text/event-stream"},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)
    result = await client.generate_page("plan-1", "Bearer user-token")
    assert result["schema"] == {"elements": []}
    await client.aclose()
