"""X-Trace-Id 透传：把 Agent 的 runId 带到 free-ai 的质量指标上。

为什么这条链路必须存在：编辑器里的 AI 助手走 free-agent（独立服务、独立存储），
前端只拿得到 **Agent 的** runId，拿不到 free-ai 的 assistantMessageId。
没有这根线，「用户到底采不采这次生成」就永远挂不回 free-ai 的 ai_gen_metrics，
而采用率是唯一能回答"生成质量行不行"的信号。

⚠️ 断言一律用 `headers.get(...)`：httpx 的 `Headers.items()` 会把键名**转小写**，
`dict(headers)["X-Trace-Id"]` 必然 KeyError —— 这是测试写法问题，不是代码没发头。
"""

import httpx
import pytest

from free_agent.clients.java import TRACE_HEADER, JavaToolClient, trace_scope


def _client_with(handler) -> JavaToolClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    return JavaToolClient("http://java", http_client=http)


def _sse_body() -> bytes:
    return b'event: done\ndata: {"result": {"schema": {"pageId": "p1"}}}\n\n'


@pytest.mark.asyncio
async def test_generate_page_sends_trace_header() -> None:
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["trace"] = request.headers.get(TRACE_HEADER)
        captured["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200, content=_sse_body(), headers={"content-type": "text/event-stream"}
        )

    client = _client_with(handler)
    with trace_scope("run-abc"):
        await client.generate_page("plan-1", "Bearer t")
    await client.aclose()

    assert captured["trace"] == "run-abc"
    # 原有头不能被覆盖：Authorization 仍是业务鉴权的唯一来源
    assert captured["auth"] == "Bearer t"


@pytest.mark.asyncio
async def test_modify_page_sends_trace_header() -> None:
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["trace"] = request.headers.get(TRACE_HEADER)
        return httpx.Response(
            200, content=_sse_body(), headers={"content-type": "text/event-stream"}
        )

    client = _client_with(handler)
    with trace_scope("run-xyz"):
        await client.modify_page("改一下", {"pageId": "p1"}, "Bearer t")
    await client.aclose()

    assert captured["trace"] == "run-xyz"


@pytest.mark.asyncio
async def test_non_stream_call_also_carries_trace_header() -> None:
    """plan_page 走 _post → _request 这条路，同样要带上。

    否则"page/plan 阶段的失败在这条 trace 下查不到"，排查时会断链。
    """
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["trace"] = request.headers.get(TRACE_HEADER)
        return httpx.Response(200, json={"code": 0, "data": {"plan": {"summary": "x"}}})

    client = _client_with(handler)
    with trace_scope("run-plan"):
        await client.plan_page("做个营收页", "Bearer t")
    await client.aclose()

    assert captured["trace"] == "run-plan"


@pytest.mark.asyncio
async def test_no_trace_header_when_scope_not_set() -> None:
    """没有 trace 时不发这个头，而不是发空值。

    空值会在 free-ai 日志里刷出一堆 `X-Trace-Id:` 空行，排查时误导人。
    """
    captured: dict[str, bool] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["present"] = TRACE_HEADER in {k.lower() for k in request.headers}
        return httpx.Response(
            200, content=_sse_body(), headers={"content-type": "text/event-stream"}
        )

    client = _client_with(handler)
    await client.generate_page("plan-1", "Bearer t")
    await client.aclose()

    assert captured["present"] is False


@pytest.mark.asyncio
async def test_scope_is_restored_after_exit() -> None:
    """退出作用域后必须恢复，否则同一个 worker 上后续 run 会带上别人的 trace。"""
    captured: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.headers.get(TRACE_HEADER))
        return httpx.Response(
            200, content=_sse_body(), headers={"content-type": "text/event-stream"}
        )

    client = _client_with(handler)
    with trace_scope("run-1"):
        await client.generate_page("plan-1", "Bearer t")
    await client.generate_page("plan-1", "Bearer t")
    await client.aclose()

    assert captured == ["run-1", None]
