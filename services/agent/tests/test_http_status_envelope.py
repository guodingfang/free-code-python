"""契约测试：所有 /api/* 一律返回 HTTP 200，业务成败只看 body.code。

这条约定是平台级的（Java 服务的 GlobalExceptionHandler 每个 handler 都标了
`@ResponseStatus(HttpStatus.OK)`），但本服务早期直接回真实状态码（401/404/422）。
后果不是"风格不统一"，而是前端会坏：统一拦截器里 `if (!response.ok)` 会把
「会话不存在」「参数不合法」这类正常业务错误显示成"网络异常"，且丢掉后端 message。

这些用例的价值在于**防止回退** —— 改异常处理器很容易顺手把 status_code 写回真实值。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from free_agent.main import app


def _client() -> TestClient:
    # raise_server_exceptions=False：兜底 handler 会把未预期异常转成 200+5000，
    # 测试进程里不该因为 TestClient 默认抛异常而看不到真实响应。
    return TestClient(app, raise_server_exceptions=False)


def test_unknown_conversation_returns_200_with_1100() -> None:
    """会话不存在 → HTTP 200 + code 1100（不是 404）。"""
    client = _client()
    response = client.post(
        "/api/agent/conversations/rename",
        json={"id": "does-not-exist", "title": "x"},
        headers={"Authorization": "Bearer test-token", "X-User-Id": "1", "X-Username": "tester"},
    )
    assert response.status_code == 200, "业务错误不该用 HTTP 状态码表达"
    assert response.json()["code"] == 1100


def test_validation_error_returns_200_with_1001() -> None:
    """参数校验失败 → HTTP 200 + code 1001（不是 422）。"""
    client = _client()
    # title 为空 → 触发 pydantic 校验（min_length=1）
    response = client.post(
        "/api/agent/conversations/rename",
        json={"id": "abc", "title": ""},
        headers={"Authorization": "Bearer test-token", "X-User-Id": "1", "X-Username": "tester"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 1001
    # data 必须是可安全序列化的（早期直接塞 exc.errors() 会在带 Exception ctx 时崩）
    assert body["data"] is not None


def test_missing_authorization_returns_200_with_1002() -> None:
    """未认证 → HTTP 200 + code 1002（不是 401）。"""
    client = _client()
    response = client.post("/api/agent/conversations/list", json={})
    assert response.status_code == 200
    assert response.json()["code"] == 1002


def test_unknown_route_returns_200_with_1100() -> None:
    """路径写错 → 也包成信封回 200，前端不必为"路径不存在"单独处理。"""
    client = _client()
    response = client.get("/api/agent/no-such-endpoint")
    assert response.status_code == 200
    assert response.json()["code"] == 1100


def test_unhandled_exception_returns_200_with_5000(monkeypatch) -> None:
    """未预期异常 → HTTP 200 + code 5000，与 Java 的 GlobalExceptionHandler 对齐。"""

    from free_agent.agent.service import AgentService

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("模拟未预期崩溃")

    monkeypatch.setattr(AgentService, "rename_conversation", staticmethod(boom))

    client = _client()
    response = client.post(
        "/api/agent/conversations/rename",
        json={"id": "abc", "title": "x"},
        headers={"Authorization": "Bearer test-token", "X-User-Id": "1", "X-Username": "tester"},
    )
    assert response.status_code == 200
    assert response.json()["code"] == 5000


def test_approve_permission_denied_returns_1004(monkeypatch) -> None:
    """Java @RequirePerm 的 1004 必须透传，不能被兜底 handler 变成 5000。"""
    from free_agent.agent.service import AgentService
    from free_agent.clients.java import JavaToolError

    async def deny(*_args: object, **_kwargs: object) -> None:
        raise JavaToolError(1004, "缺少功能权限: page:update")

    monkeypatch.setattr(AgentService, "approve", staticmethod(deny))
    client = _client()
    response = client.post(
        "/api/agent/runs/run-1/approve",
        json={"name": "草稿"},
        headers={"Authorization": "Bearer test-token", "X-User-Id": "1", "X-Username": "tester"},
    )
    assert response.status_code == 200
    assert response.json()["code"] == 1004
    assert "page:update" in response.json()["message"]


def test_publish_permission_denied_returns_1004(monkeypatch) -> None:
    from free_agent.agent.service import AgentService
    from free_agent.clients.java import JavaToolError

    async def deny(*_args: object, **_kwargs: object) -> None:
        raise JavaToolError(1004, "缺少功能权限: page:publish")

    monkeypatch.setattr(AgentService, "publish", staticmethod(deny))
    client = _client()
    response = client.post(
        "/api/agent/runs/run-1/publish",
        json={"env": "prod"},
        headers={"Authorization": "Bearer test-token", "X-User-Id": "1", "X-Username": "tester"},
    )
    assert response.status_code == 200
    assert response.json()["code"] == 1004
