from typing import Any

import pytest

from app.agent.models import AgentRunRequest
from app.agent.service import AgentService


class FakeLlm:
    enabled = True

    def __init__(self, action: str) -> None:
        self.action = action

    async def route(self, goal: str) -> str:
        assert goal
        return self.action


class FakeJavaClient:
    async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        return {
            "pageId": page_id,
            "pageName": "营收总览",
            "moduleId": "10",
            "version": 14,
            "elements": [{"id": "root"}],
        }

    async def search_knowledge(
        self, query: str, authorization: str, page: int = 1, page_size: int = 12
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert query
        return {"total": 1, "list": [{"documentId": "d1", "title": "需求", "score": 0.9}]}

    async def list_components(
        self, authorization: str, keyword: str | None = None, page: int = 1, page_size: int = 20
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        return {"total": 1, "list": [{"type": "Button", "name": "按钮"}]}

    async def list_metrics(
        self, authorization: str, page: int = 1, page_size: int = 50
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        return {"total": 1, "list": [{"code": "REV_TOTAL_FEE", "name": "持仓总电费", "unit": "元"}]}

    async def plan_page(
        self, goal: str, authorization: str, page_id: str | None = None
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert goal
        return {
            "planId": "plan-1",
            "summary": "规划一个营收页面",
            "confidence": "high",
            "sections": [{"title": "概览"}],
            "citations": [],
            "openQuestions": ["数据来源？"],
            "risks": [],
            "warnings": [],
        }


@pytest.mark.asyncio
async def test_page_run_records_step_and_summary() -> None:
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="分析页面", pageId="2103034169192497154"),
        "Bearer user-token",
    )

    assert run.status == "succeeded"
    assert run.steps[0].tool == "get_page"
    assert run.result is not None
    assert run.result["pageName"] == "营收总览"


@pytest.mark.asyncio
async def test_search_run_records_citations() -> None:
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    run = await service.run(AgentRunRequest(goal="查营收需求"), "Bearer user-token")

    assert run.status == "succeeded"
    assert run.steps[0].tool == "search_knowledge"
    assert run.result is not None
    assert run.result["returned"] == 1


@pytest.mark.asyncio
async def test_llm_router_can_select_components() -> None:
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        FakeLlm("list_components"),  # type: ignore[arg-type]
    )
    run = await service.run(AgentRunRequest(goal="有哪些按钮组件"), "Bearer user-token")

    assert run.status == "succeeded"
    assert run.steps[0].tool == "list_components"
    assert run.result is not None
    assert run.result["types"][0]["type"] == "Button"


@pytest.mark.asyncio
async def test_llm_router_falls_back_when_disabled() -> None:
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    run = await service.run(AgentRunRequest(goal="查需求"), "Bearer user-token")

    assert run.status == "succeeded"
    assert run.steps[0].tool == "search_knowledge"

@pytest.mark.asyncio
async def test_llm_router_can_select_plan() -> None:
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        FakeLlm("plan_page"),  # type: ignore[arg-type]
    )
    run = await service.run(AgentRunRequest(goal="生成一个营收页面"), "Bearer user-token")

    assert run.status == "succeeded"
    assert run.steps[0].tool == "plan_page"
    assert run.result is not None
    assert run.result["planId"] == "plan-1"
    assert run.result["sectionCount"] == 1
