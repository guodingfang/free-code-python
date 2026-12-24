"""``/api/agent/stream`` 把工具进度事件与运行状态交错下发。"""

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

from free_agent.agent.models import AgentRun, AgentRunRequest, AgentStep
from free_agent.agent.progress import emit_progress
from free_agent.api import runs as runs_api
from free_agent.main import app


class _FakeService:
    """只用于 SSE 合并测试：发一条进度 + 一个带步骤的状态。"""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def stream(
        self,
        request: AgentRunRequest,
        authorization: str,
        run_id: str | None = None,
        user_id: str = "",
        lesson_mode: str = "auto",
    ):
        emit_progress(
            {
                "type": "tool.progress",
                "tool": "generate_page",
                "phase": "content",
                "preview": "{\"elements\"",
            }
        )
        await asyncio.sleep(0)
        yield AgentRun(
            id=run_id or "run-1",
            user_id=user_id,
            goal=request.goal,
            status="succeeded",
            steps=[AgentStep(index=1, tool="generate_page", status="succeeded", latency_ms=1)],
            created_at="2026-01-01T00:00:00+00:00",
        )


def test_stream_interleaves_tool_progress_and_step_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runs_api, "AgentService", _FakeService)
    client = TestClient(app)
    headers = {
        "Authorization": "Bearer test-token",
        "X-User-Id": "stream-progress-test",
    }
    with client.stream(
        "POST", "/api/agent/stream", json={"goal": "生成页面"}, headers=headers
    ) as response:
        body = "".join(response.iter_text())

    assert "event: run.started" in body
    assert "event: step.progress" in body
    assert "event: step.completed" in body
    assert "event: run.completed" in body
    # 进度先于步骤完成事件：用户先看到「正在生成」，而不是等 80s 后直接看到结果
    assert body.index("event: step.progress") < body.index("event: step.completed")
    assert "tool.progress" in body
