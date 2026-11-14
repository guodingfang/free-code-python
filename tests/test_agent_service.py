from typing import Any

import pytest

from app.agent.models import AgentRunRequest
from app.agent.service import AgentService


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
