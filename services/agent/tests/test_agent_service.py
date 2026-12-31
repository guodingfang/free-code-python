from typing import Any

import pytest

from free_agent.agent.approve import AgentApproveRequest
from free_agent.agent.models import AgentRun, AgentRunRequest
from free_agent.agent.progress import progress_scope
from free_agent.agent.service import AgentService


class FakeLlm:
    enabled = True

    def __init__(self, action: str) -> None:
        self.action = action
        self.calls = 0

    async def next_action(
        self,
        goal: str,
        observations: list[dict[str, Any]],
        history: str = "",
        lessons: list[str] | None = None,
    
    ) -> dict[str, str]:
        assert goal
        self.calls += 1
        if self.calls == 1:
            return {"action": self.action, "answer": ""}
        return {"action": "final", "answer": "完成"}


class FakeJavaClient:
    last_page_schema: dict[str, Any] | None = None

    async def active_lessons(
        self, authorization: str, layer: str = "reason"
    ) -> list[dict[str, Any]]:
        """默认不给规则：绝大多数用例关心的是图本身的判定顺序，不是注入。"""
        return []

    async def repair_page(
        self,
        page_schema: dict[str, Any],
        error_summary: str,
        authorization: str,
        page_id: str | None = None,
        module_id: str | None = None,
        timeout_seconds: float = 180.0,
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert page_schema
        assert error_summary
        return {
            "schema": {"elements": [{"id": "root", "type": "PageContainer"}]},
            "validated": True,
            "validation": {"errors": [], "warnings": []},
        }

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

    async def publish_page(
        self, page_id: str, env: str, authorization: str
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert page_id == "page-1"
        assert env == "prod"
        return {"id": page_id}

    async def create_page(
        self,
        name: str,
        description: str | None,
        authorization: str,
        *,
        module_id: str | None = None,
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert name
        assert module_id == "10"
        return {"id": "page-1"}

    async def update_page(
        self, page_id: str, schema: dict[str, Any], authorization: str
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert page_id == "page-1"
        assert schema
        return {"id": page_id}

    async def modify_page(
        self,
        goal: str,
        page_schema: dict[str, Any],
        authorization: str,
        page_id: str | None = None,
        module_id: str | None = None,
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert page_schema
        changed = dict(page_schema)
        changed["pageName"] = "已修改"
        return {
            "schema": changed,
            "validated": True,
            "validation": {"errors": [], "warnings": []},
            "repairRounds": 0,
            "truncated": False,
        }

    async def confirm_plan(
        self, plan_id: str, plan: dict[str, Any], authorization: str
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert plan_id == "plan-1"
        assert plan
        return {"planId": plan_id, "status": "confirmed"}

    async def generate_page(
        self,
        plan_id: str,
        authorization: str,
        page_id: str | None = None,
        page_schema: dict[str, Any] | None = None,
        module_id: str | None = None,
    ) -> dict[str, Any]:
        assert authorization == "Bearer user-token"
        assert plan_id == "plan-1"
        FakeJavaClient.last_page_schema = page_schema
        return {
            "schema": {"elements": [{"id": "root"}]},
            "validated": True,
            "validation": {"errors": [], "warnings": []},
            "repairRounds": 0,
            "truncated": False,
        }

    async def plan_page(
        self, goal: str, authorization: str, page_id: str | None = None,
        module_id: str | None = None,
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
            "plan": {"summary": "plan"}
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
    run = await service.run(AgentRunRequest(goal="规划一个营收页面"), "Bearer user-token")

    assert run.status == "succeeded"
    assert run.steps[0].tool == "plan_page"
    assert run.result is not None
    assert run.result["planId"] == "plan-1"
    assert run.result["sectionCount"] == 1

class SequenceLlm:
    enabled = True

    def __init__(self, actions: list[str]) -> None:
        self.actions = actions
        self.index = 0

    async def next_action(
        self,
        goal: str,
        observations: list[dict[str, Any]],
        history: str = "",
        lessons: list[str] | None = None,
    
    ) -> dict[str, str]:
        assert goal
        if self.index >= len(self.actions):
            return {"action": "final", "answer": "完成"}
        action = self.actions[self.index]
        self.index += 1
        return {"action": action, "answer": ""}


@pytest.mark.asyncio
async def test_react_loop_can_run_multiple_tools() -> None:
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        SequenceLlm(["search_knowledge", "plan_page"]),  # type: ignore[arg-type]
    )
    run = await service.run(AgentRunRequest(goal="先查再规划"), "Bearer user-token")

    assert run.status == "succeeded"
    assert [step.tool for step in run.steps] == ["search_knowledge", "plan_page"]
    assert run.result is not None
    assert run.result["planId"] == "plan-1"

@pytest.mark.asyncio
async def test_plan_then_generate_returns_draft() -> None:
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        SequenceLlm(["plan_page", "generate_page"]),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="做一个页面"), "Bearer user-token"
    )

    assert run.status == "succeeded"
    assert [step.tool for step in run.steps] == ["plan_page", "confirm_plan", "generate_page"]
    assert run.result is not None
    assert run.result["validated"] is True

@pytest.mark.asyncio
async def test_approve_saves_generated_draft() -> None:

    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        SequenceLlm(["plan_page"]),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="规划并生成页面", moduleId="10", mode="create"), "Bearer user-token"
    )
    approved = await service.approve(
        run.id, AgentApproveRequest(name="营收草稿"), "Bearer user-token"
    )

    assert approved.saved_page_id == "page-1"
    assert approved.approval_required is False

@pytest.mark.asyncio
async def test_approve_normalizes_dotted_schema_keys() -> None:
    from free_agent.agent.schema import normalize_dotted_keys

    normalized = normalize_dotted_keys({"config": {"props": {"formItem.name": "x"}}})
    assert normalized == {"config": {"props": {"formItem": {"name": "x"}}}}

@pytest.mark.asyncio
async def test_publish_requires_saved_page() -> None:
    from free_agent.agent.publish import AgentPublishRequest

    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        SequenceLlm(["plan_page"]),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="规划并生成页面", moduleId="10", mode="create"), "Bearer user-token"
    )
    approved = await service.approve(
        run.id, AgentApproveRequest(name="营收草稿"), "Bearer user-token"
    )
    published = await service.publish(
        approved.id, AgentPublishRequest(env="prod"), "Bearer user-token"
    )

    assert published.published is True

@pytest.mark.asyncio
async def test_run_registry_cancel() -> None:
    import asyncio

    from free_agent.agent.registry import RunRegistry

    registry = RunRegistry()
    task = asyncio.create_task(asyncio.sleep(10))
    registry.register("r1", task)
    assert registry.cancel("r1") is task
    task.cancel()

@pytest.mark.asyncio
async def test_run_history_filters_by_user_and_status() -> None:
    import uuid

    service = AgentService(FakeJavaClient(), FakeLlm("search_knowledge"))  # type: ignore[arg-type]
    user_a = f"u1-{uuid.uuid4()}"
    user_b = f"u2-{uuid.uuid4()}"
    await service.run(AgentRunRequest(goal="user-a 查询"), "Bearer user-token", user_id=user_a)
    await service.run(AgentRunRequest(goal="user-b 查询"), "Bearer user-token", user_id=user_b)

    rows, total = await AgentService.list(user_a, page=1, page_size=20)
    assert total == 1
    assert rows[0].user_id == user_a
    assert rows[0].goal == "user-a 查询"

@pytest.mark.asyncio
async def test_generate_receives_current_page_schema() -> None:
    schema = {
        "pageId": "page-1",
        "pageName": "当前页面",
        "elements": [{"id": "root"}],
        "elementsMap": {},
        "apis": {},
        "dicts": [],
        "variables": [],
        "events": [],
    }

    class PageFake(FakeJavaClient):
        async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
            return schema

    service = AgentService(PageFake(), SequenceLlm(["plan_page"]))  # type: ignore[arg-type]
    await service.run(
        AgentRunRequest(goal="规划并生成页面", pageId="page-1", mode="create"), "Bearer user-token"
    )

    assert FakeJavaClient.last_page_schema == schema

@pytest.mark.asyncio
async def test_create_mode_forces_chain_without_any_keyword() -> None:
    """Explicit mode replaces the old keyword tables.

    The goal here contains no generation wording at all; only ``mode`` says what
    the caller wants, which is what the frontend actually knows.
    """

    class EmptyPageFake(FakeJavaClient):
        async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
            return {"pageId": page_id, "elements": [], "elementsMap": {}, "apis": {}, "variables": []}

    service = AgentService(EmptyPageFake())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="营收总览", pageId="page-1", mode="create"),
        "Bearer user-token",
    )

    assert [step.tool for step in run.steps] == [
        "get_page",
        "plan_page",
        "confirm_plan",
        "generate_page",
    ]
    assert run.result is not None
    assert "schema" in run.result

@pytest.mark.asyncio
async def test_llm_page_intent_completes_chain_in_auto_mode() -> None:
    """When the model decides a page is wanted, the chain finishes without it.

    The model only has to say ``generate_page`` once; the remaining steps are
    driven deterministically so a later wavering decision cannot strand the run.
    """
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        SequenceLlm(["plan_page", "generate_page"]),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="营收总览看板"), "Bearer user-token"
    )

    assert [step.tool for step in run.steps] == [
        "plan_page",
        "confirm_plan",
        "generate_page",
    ]

@pytest.mark.asyncio
async def test_plan_only_when_model_does_not_ask_for_page() -> None:
    """Planning alone is a legitimate result; we must not invent a page."""
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        FakeLlm("plan_page"),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="营收总览大概怎么做", pageId="page-1"), "Bearer user-token"
    )

    assert [step.tool for step in run.steps] == ["get_page", "plan_page"]
    assert run.result is not None
    assert "schema" not in run.result

@pytest.mark.asyncio
async def test_repeated_read_tool_is_not_called_twice() -> None:
    """A model that keeps asking for the same read tool must not loop to the cap."""
    service = AgentService(
        FakeJavaClient(),  # type: ignore[arg-type]
        SequenceLlm(["list_metrics", "list_metrics", "list_metrics"]),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="有哪些指标"), "Bearer user-token"
    )

    # 只真正调用一次；模型第二次要同一个工具时被拦下并记为 skipped，随后收尾。
    # 「记为 skipped」是刻意的：过去这一步被静默丢弃，于是"模型爱重复调同一个工具"
    # 这个信号在数据里完全看不到，挖规则时也就永远学不到。
    assert [step.tool for step in run.steps] == ["list_metrics", "list_metrics"]
    assert [step.status for step in run.steps] == ["succeeded", "skipped"]

@pytest.mark.asyncio
async def test_conversation_keeps_history_and_follow_up() -> None:
    service = AgentService(FakeJavaClient(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    conversation = await service.create_conversation("u-conv", "营收会话")
    first = await service.run(
        AgentRunRequest(
            goal="营收总览生成",
            pageId="page-1",
            conversationId=conversation.id,
            mode="create",
        ),
        "Bearer user-token",
        user_id="u-conv",
    )
    assert first.result is not None
    assert first.result["agent"]["kind"] == "page_draft"
    assert first.result["agent"]["artifacts"]["schema"]

    second = await service.run(
        AgentRunRequest(goal="再大一点", conversationId=conversation.id, mode="create"),
        "Bearer user-token",
        user_id="u-conv",
    )
    assert second.page_id == "page-1"
    assert second.conversation_id == conversation.id
    assert second.status == "succeeded"

    detail = await AgentService.get_conversation(conversation.id, "u-conv")
    assert len(detail.messages) >= 4

@pytest.mark.asyncio
async def test_simple_modify_uses_fast_path_and_diff() -> None:
    schema = {
        "pageId": "page-1",
        "pageName": "旧页面",
        "elements": [{"id": "title", "type": "Title"}],
        "elementsMap": {"title": {"id": "title", "type": "Title", "name": "标题"}},
        "apis": {},
        "variables": [],
    }
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(
            goal="把标题改大一点",
            pageId="page-1",
            pageSchema=schema,
            baseVersion=14,
            mode="modify",
        ),
        "Bearer user-token",
    )

    assert [step.tool for step in run.steps] == ["modify_page"]
    assert run.result is not None
    assert run.result["agent"]["kind"] == "page_modify"
    assert run.result["agent"]["artifacts"]["schema"]["pageName"] == "已修改"
    assert "diff" in run.result["agent"]["artifacts"]

@pytest.mark.asyncio
async def test_approve_rejects_stale_base_version() -> None:
    schema = {
        "pageId": "page-1",
        "pageName": "旧页面",
        "elements": [{"id": "title", "type": "Title"}],
        "elementsMap": {"title": {"id": "title", "type": "Title"}},
        "apis": {},
        "variables": [],
    }
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(
            goal="把标题改大一点",
            pageId="page-1",
            pageSchema=schema,
            baseVersion=13,
            mode="modify",
        ),
        "Bearer user-token",
    )

    with pytest.raises(ValueError, match="页面已被修改"):
        await service.approve(
            run.id, AgentApproveRequest(name="草稿"), "Bearer user-token"
        )


@pytest.mark.asyncio
async def test_approve_accepts_semver_base_version_matching_legacy_int() -> None:
    """页面版本改成 1.0.x 后，baseVersion 传语义化字符串、页面仍返回旧整数也能判等。"""
    schema = {
        "pageId": "page-1",
        "pageName": "旧页面",
        "elements": [{"id": "title", "type": "Title"}],
        "elementsMap": {"title": {"id": "title", "type": "Title"}},
        "apis": {},
        "variables": [],
    }
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(
            goal="把标题改大一点",
            pageId="page-1",
            pageSchema=schema,
            baseVersion="1.0.14",
            mode="modify",
        ),
        "Bearer user-token",
    )

    approved = await service.approve(
        run.id, AgentApproveRequest(name="草稿"), "Bearer user-token"
    )

    assert approved.saved_page_id == "page-1"


@pytest.mark.asyncio
async def test_approve_compares_semver_base_version_as_string() -> None:
    """两边都是 1.0.x 时按字符串比较（1.0.9 与 1.0.10 不能按数值截断）。"""
    class SemverJava(FakeJavaClient):  # type: ignore[misc]
        async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
            page = await super().get_page(page_id, authorization)
            page["version"] = "1.0.10"
            return page

    schema = {
        "pageId": "page-1",
        "pageName": "旧页面",
        "elements": [{"id": "title", "type": "Title"}],
        "elementsMap": {"title": {"id": "title", "type": "Title"}},
        "apis": {},
        "variables": [],
    }
    service = AgentService(SemverJava())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(
            goal="把标题改大一点",
            pageId="page-1",
            pageSchema=schema,
            baseVersion="1.0.9",
            mode="modify",
        ),
        "Bearer user-token",
    )

    with pytest.raises(ValueError, match="页面已被修改"):
        await service.approve(
            run.id, AgentApproveRequest(name="草稿"), "Bearer user-token"
        )


@pytest.mark.asyncio
async def test_failed_step_reports_error_in_answer() -> None:
    from free_agent.clients.java import JavaToolError

    class Failing(FakeJavaClient):
        async def plan_page(
            self, goal: str, authorization: str, page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            raise JavaToolError(1200, "AI 服务连接失败，请稍后重试")

    service = AgentService(Failing(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="规划一个营收页面"), "Bearer user-token"
    )

    assert run.status == "failed"
    assert run.answer is not None
    assert "AI 服务连接失败" in run.answer
    assert "已完成" not in run.answer


@pytest.mark.asyncio
async def test_transient_plan_failure_retries_once() -> None:
    from free_agent.clients.java import JavaToolError

    calls = {"n": 0}

    class Flaky(FakeJavaClient):
        async def plan_page(
            self, goal: str, authorization: str, page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise JavaToolError(1200, "AI 服务连接失败，请稍后重试")
            return {
                "planId": "plan-1",
                "summary": "ok",
                "confidence": "high",
                "sections": [],
                "citations": [],
                "risks": [],
                "openQuestions": [],
                "warnings": [],
                "plan": {"summary": "ok"},
            }

    service = AgentService(Flaky(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    run = await service.run(AgentRunRequest(goal="规划一个营收页面"), "Bearer user-token")

    assert calls["n"] == 2
    assert run.steps[0].status == "succeeded"
    assert run.steps[0].detail == "重试 1 次后成功"


@pytest.mark.asyncio
async def test_business_plan_failure_is_not_retried() -> None:
    from free_agent.clients.java import JavaToolError

    calls = {"n": 0}

    class Rejected(FakeJavaClient):
        async def plan_page(
            self, goal: str, authorization: str, page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            calls["n"] += 1
            raise JavaToolError(1003, "无权限")

    service = AgentService(Rejected(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    run = await service.run(AgentRunRequest(goal="规划一个营收页面"), "Bearer user-token")

    assert calls["n"] == 1
    assert run.status == "failed"
    assert run.answer is not None
    assert "无权限" in run.answer

@pytest.mark.asyncio
async def test_stale_running_run_is_reconciled() -> None:
    from free_agent.agent.store import run_store

    run = AgentRun(
        id="stale-run-1",
        user_id="u-stale",
        goal="卡死的运行",
        status="running",
        created_at="2026-01-01T00:00:00+00:00",
    )
    await run_store.save(run)

    fetched = await AgentService.get("stale-run-1")

    assert fetched is not None
    assert fetched.status == "failed"
    assert "运行中断" in (fetched.error or "")


@pytest.mark.asyncio
async def test_client_disconnect_marks_run_cancelled() -> None:
    from contextlib import aclosing

    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    async with aclosing(
        service.stream(AgentRunRequest(goal="营收总览 指标 口径"), "Bearer user-token")
    ) as stream:
        first = await stream.__anext__()

    stored = await AgentService.get(first.id)

    assert stored is not None
    assert stored.status == "cancelled"
    assert stored.error == "客户端断开连接"


@pytest.mark.asyncio
async def test_conversation_detail_exposes_last_run_status() -> None:
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]
    conversation = await service.create_conversation("u-status", "状态会话")
    run = await service.run(
        AgentRunRequest(goal="营收总览 指标 口径", conversationId=conversation.id),
        "Bearer user-token",
        user_id="u-status",
    )

    detail = await AgentService.get_conversation(conversation.id, "u-status")

    assert detail.last_run_status == run.status
    assert any(message.run_id == run.id for message in detail.messages)


@pytest.mark.asyncio
async def test_second_turn_uses_previous_schema_as_base() -> None:
    class PageFake(FakeJavaClient):
        async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
            return {
                "pageId": page_id,
                "pageName": "库里的旧页面",
                "elements": [{"id": "stale"}],
                "elementsMap": {"stale": {"id": "stale", "type": "Text"}},
            }

        async def modify_page(
            self,
            goal: str,
            page_schema: dict[str, Any],
            authorization: str,
            page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            FakeJavaClient.last_page_schema = page_schema
            changed = dict(page_schema)
            changed["pageName"] = "第二轮"
            return {
                "schema": changed,
                "validated": True,
                "validation": {"errors": [], "warnings": []},
                "repairRounds": 0,
                "truncated": False,
            }

    generation_schema = {
        "pageId": "page-1",
        "pageName": "第一轮产物",
        "elements": [{"id": "fresh"}],
        "elementsMap": {"fresh": {"id": "fresh", "type": "CardPro"}},
    }

    class FirstTurnClient(PageFake):
        async def plan_page(
            self, goal: str, authorization: str, page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "planId": "plan-1",
                "summary": "ok",
                "confidence": "high",
                "sections": [],
                "citations": [],
                "risks": [],
                "openQuestions": [],
                "warnings": [],
                "plan": {"summary": "ok"},
            }

        async def generate_page(
            self,
            plan_id: str,
            authorization: str,
            page_id: str | None = None,
            page_schema: dict[str, Any] | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": generation_schema,
                "validated": True,
                "validation": {"errors": [], "warnings": []},
                "repairRounds": 0,
                "truncated": False,
            }

    client = FirstTurnClient()
    service = AgentService(client)  # type: ignore[arg-type]
    conversation = await service.create_conversation("u-base", "基线会话", "page-1")
    await service.run(
        AgentRunRequest(goal="生成营收页面", pageId="page-1", conversationId=conversation.id, mode="create"),
        "Bearer user-token",
        user_id="u-base",
    )

    FakeJavaClient.last_page_schema = None
    await service.run(
        AgentRunRequest(goal="把标题改大一点", conversationId=conversation.id, mode="modify"),
        "Bearer user-token",
        user_id="u-base",
    )

    assert FakeJavaClient.last_page_schema is not None
    assert FakeJavaClient.last_page_schema["pageName"] == "第一轮产物"
    assert "fresh" in (FakeJavaClient.last_page_schema.get("elementsMap") or {})
@pytest.mark.asyncio
async def test_assistant_message_carries_kind_and_summary() -> None:
    schema = {
        "pageId": "page-1",
        "pageName": "营收总览",
        "elements": [
            {
                "id": "root",
                "type": "PageContainer",
                "elements": [
                    {"id": "b1", "type": "CardPro", "name": "筛选区"},
                    {"id": "b2", "type": "CardPro", "name": "指标卡"},
                ],
            }
        ],
        "elementsMap": {},
    }

    class DraftClient(FakeJavaClient):
        async def plan_page(
            self, goal: str, authorization: str, page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "planId": "plan-1",
                "summary": "ok",
                "confidence": "high",
                "sections": [],
                "citations": [],
                "risks": [],
                "openQuestions": [],
                "warnings": [],
                "plan": {"summary": "ok"},
            }

        async def generate_page(
            self,
            plan_id: str,
            authorization: str,
            page_id: str | None = None,
            page_schema: dict[str, Any] | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": schema,
                "validated": True,
                "validation": {"errors": [], "warnings": []},
                "repairRounds": 0,
                "truncated": False,
            }

    service = AgentService(DraftClient())  # type: ignore[arg-type]
    conversation = await service.create_conversation("u-msg", "摘要会话", "page-1")
    await service.run(
        AgentRunRequest(goal="生成营收页面", pageId="page-1", conversationId=conversation.id, mode="create"),
        "Bearer user-token",
        user_id="u-msg",
    )

    detail = await AgentService.get_conversation(conversation.id, "u-msg")
    assistant = [m for m in detail.messages if m.role == "assistant"]
    assert assistant
    message = assistant[-1]
    assert message.kind == "page_draft"
    assert message.run_status == "succeeded"
    assert message.summary is not None
    assert "营收总览" in message.content
    assert "筛选区" in message.content
    assert "校验通过" in message.content
@pytest.mark.asyncio
async def test_empty_generated_schema_is_marked_failed() -> None:
    class EmptyDraftClient(FakeJavaClient):
        async def plan_page(
            self, goal: str, authorization: str, page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "planId": "plan-1",
                "summary": "ok",
                "confidence": "high",
                "sections": [],
                "citations": [],
                "risks": [],
                "openQuestions": [],
                "warnings": [],
                "plan": {"summary": "ok"},
            }

        async def generate_page(
            self,
            plan_id: str,
            authorization: str,
            page_id: str | None = None,
            page_schema: dict[str, Any] | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": {},
                "validated": False,
                "validation": {"errors": [], "warnings": []},
                "repairRounds": 0,
                "truncated": False,
            }

    service = AgentService(EmptyDraftClient(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    run = await service.run(AgentRunRequest(goal="生成营收页面", mode="create"), "Bearer user-token")

    assert run.status == "failed"
    assert run.approval_required is False
    assert run.error is not None
    assert "结果为空" in run.error
    assert run.answer is not None
    assert "执行失败" in run.answer
@pytest.mark.asyncio
async def test_create_page_goal_triggers_plan_and_generate() -> None:
    service = AgentService(FakeJavaClient(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(
            goal="新建一个营收总览页面，包含筛选区、指标卡、趋势图和明细表", mode="create"),
        "Bearer user-token",
    )

    tools = [step.tool for step in run.steps]
    assert tools == ["plan_page", "confirm_plan", "generate_page"]
    assert run.result is not None
    assert run.result["agent"]["kind"] == "page_draft"
@pytest.mark.asyncio
async def test_list_reconciles_stale_running_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from free_agent.agent import store as store_module

    stale = AgentRun(
        id="stale-list-1",
        user_id="u-list",
        goal="列表里的僵尸",
        status="running",
        created_at="2026-01-01T00:00:00+00:00",
    )

    async def fake_list(
        user_id: str,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
    ) -> tuple[list[AgentRun], int]:
        return [stale], 1

    monkeypatch.setattr(store_module.run_store, "list", fake_list)

    rows, total = await AgentService.list("u-list", page=1, page_size=20)

    assert total == 1
    assert rows[0].status == "failed"
    assert "运行中断" in (rows[0].error or "")
@pytest.mark.asyncio
async def test_modify_exposes_validation_in_artifacts() -> None:
    validation = {
        "validated": True,
        "errors": [],
        "warnings": [{"code": "CONTRACT_STYLE_DEFAULTED", "severity": "info"}],
    }
    schema = {
        "pageId": "page-1",
        "pageName": "营收总览",
        "elements": [{"id": "root"}],
        "elementsMap": {"root": {"id": "root", "type": "PageContainer"}},
    }

    class ValidatingModify(FakeJavaClient):
        async def modify_page(
            self,
            goal: str,
            page_schema: dict[str, Any],
            authorization: str,
            page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": schema,
                "validated": True,
                "validation": validation,
                "diff": {"added": [], "removed": [], "modified": []},
                "repairRounds": 0,
                "truncated": False,
            }

    service = AgentService(ValidatingModify())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="把标题改大一点", pageId="page-1", mode="modify"),
        "Bearer user-token",
    )

    agent = (run.result or {})["agent"]
    assert agent["kind"] == "page_modify"
    assert agent["artifacts"]["validation"] == validation
    assert agent["summary"]["validated"] is True
    assert agent["summary"]["warningCount"] == 1
    assert agent["summary"]["topLevelElementCount"] == 1
    assert "elementCount" not in agent["summary"]


@pytest.mark.asyncio
async def test_summary_omits_validation_counters_when_not_validated() -> None:
    schema = {
        "pageId": "page-1",
        "pageName": "营收总览",
        "elements": [{"id": "root"}],
        "elementsMap": {},
    }

    class NoValidation(FakeJavaClient):
        async def modify_page(
            self,
            goal: str,
            page_schema: dict[str, Any],
            authorization: str,
            page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": schema,
                "diff": {"added": [], "removed": [], "modified": []},
                "repairRounds": 0,
                "truncated": False,
            }

    service = AgentService(NoValidation())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="把标题改大一点", pageId="page-1", mode="modify"),
        "Bearer user-token",
    )

    agent = (run.result or {})["agent"]
    assert "validation" not in agent["artifacts"]
    for absent in ("validated", "errorCount", "warningCount"):
        assert absent not in agent["summary"]
    assert agent["summary"]["topLevelElementCount"] == 1
@pytest.mark.asyncio
async def test_get_page_without_page_id_is_not_called() -> None:
    """A bare continuation turn must not call get_page with an empty id.

    Java answers that with "1001 缺少必需参数: 'id'" and the run dies for a reason
    the user cannot act on; the tool needs a pageId that the turn does not have.
    """
    calls: list[str] = []

    class RecordingFake(FakeJavaClient):
        async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
            calls.append(page_id)
            return await super().get_page(page_id, authorization)

    service = AgentService(
        RecordingFake(),  # type: ignore[arg-type]
        SequenceLlm(["get_page", "plan_page"]),  # type: ignore[arg-type]
    )
    run = await service.run(
        AgentRunRequest(goal="继续"), "Bearer user-token"
    )

    assert calls == [], "get_page must not be called without a pageId"
    assert [step.tool for step in run.steps] != ["get_page"]
    assert run.status == "succeeded"
@pytest.mark.asyncio
async def test_list_components_does_not_filter_by_goal() -> None:
    """The goal text must not be sent as a component keyword.

    "系统里有哪些组件" is a question, not a component name. Sending it as
    ``keyword`` filtered the catalog down to zero and the Agent then answered
    "there are no components" while 55 existed.
    """
    seen: list[str | None] = []

    class RecordingCatalog(FakeJavaClient):
        async def list_components(
            self,
            authorization: str,
            keyword: str | None = None,
            page: int = 1,
            page_size: int = 20,
        ) -> dict[str, Any]:
            seen.append(keyword)
            return {
                "total": 55,
                "list": [{"type": "Button", "name": "按钮"}, {"type": "LineChart", "name": "折线图"}],
            }

    service = AgentService(RecordingCatalog(), FakeLlm("list_components"))  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="系统里有哪些组件", mode="auto"), "Bearer user-token"
    )

    assert seen == [None], "list_components must not receive the goal as keyword"
    assert run.status == "succeeded"
    summary = (run.result or {}).get("agent", {}).get("summary") or {}
    assert summary.get("total") == 55, "the unfiltered total must reach the summary"


@pytest.mark.asyncio
async def test_list_materials_passes_query_and_surfaces_items() -> None:
    seen: list[tuple[str | None, str | None]] = []

    class RecordingMaterials(FakeJavaClient):
        async def list_materials(
            self,
            authorization: str,
            keyword: str | None = None,
            module_id: str | None = None,
            page: int = 1,
            page_size: int = 50,
        ) -> dict[str, Any]:
            assert authorization == "Bearer user-token"
            seen.append((keyword, module_id))
            return {
                "total": 1,
                "list": [
                    {
                        "name": "天气图标-阵雪",
                        "type": "icon",
                        "url": "/api/materials/asset?key=a",
                        "tags": ["天气"],
                    }
                ],
            }

    class QueryLlm(FakeLlm):
        async def next_action(
            self,
            goal: str,
            observations: list[dict[str, Any]],
            history: str = "",
            lessons: list[str] | None = None,
        ) -> dict[str, str]:
            self.calls += 1
            if self.calls == 1:
                return {"action": "list_materials", "query": "天气", "answer": ""}
            return {"action": "final", "answer": "有天气图标"}

    service = AgentService(RecordingMaterials(), QueryLlm("list_materials"))  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(
            goal="物料库里有哪些天气图标", mode="auto", moduleId="2112373170365976578"
        ),
        "Bearer user-token",
    )

    assert seen == [("天气", "2112373170365976578")]
    assert run.steps[0].tool == "list_materials"
    summary = (run.result or {}).get("agent", {}).get("summary") or {}
    assert summary.get("total") == 1
    assert summary["items"][0]["name"] == "天气图标-阵雪"


@pytest.mark.asyncio
async def test_module_id_reaches_page_plan() -> None:
    seen: list[str | None] = []

    class RecordingPlan(FakeJavaClient):
        async def plan_page(
            self,
            goal: str,
            authorization: str,
            page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            seen.append(module_id)
            return await super().plan_page(
                goal, authorization, page_id=page_id, module_id=module_id
            )

    service = AgentService(RecordingPlan(), FakeLlm("plan_page"))  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="规划一个页面", moduleId="2112373170365976578"),
        "Bearer user-token",
    )

    assert seen == ["2112373170365976578"]
    assert run.status == "succeeded"
@pytest.mark.asyncio
async def test_modify_carries_over_overlays_when_model_drops_them() -> None:
    """局部修改不能因为模型没回吐弹框层就把它删掉。

    overlays 是模型从未被要求编辑的大结构，漏一次就等于删掉页面上所有弹框。
    """
    overlay = {"id": "overlay_keep", "kind": "modal", "elements": [], "config": {}}
    base = {
        "pageId": "page-1",
        "pageName": "营收总览",
        "styleSetIds": ["12", "13"],
        "elements": [{"id": "root", "type": "PageContainer"}],
        "elementsMap": {},
        "overlays": [overlay],
    }
    # 模型只回主页面结构，完全不带 overlays / styleSetIds
    produced = {
        "pageName": "营收总览",
        "elements": [{"id": "root", "type": "PageContainer"}],
        "elementsMap": {},
    }

    class DroppingModify(FakeJavaClient):
        async def modify_page(
            self,
            goal: str,
            page_schema: dict[str, Any],
            authorization: str,
            page_id: str | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": produced,
                "diff": {"added": [], "removed": [], "modified": []},
                "repairRounds": 0,
                "truncated": False,
            }

    service = AgentService(DroppingModify())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="把标题改大一点", pageId="page-1", pageSchema=base, mode="modify"),
        "Bearer user-token",
    )

    agent = (run.result or {})["agent"]
    schema = agent["artifacts"]["schema"]
    assert schema["overlays"] == [overlay], "弹框层必须从基线继承"
    assert schema["styleSetIds"] == ["12", "13"], "页面级样式集必须从基线继承"

class _CapturingLlm:
    """记录决策消息里收到的规则，用来验证「规则真的进了 ReAct 决策」。"""

    enabled = True

    def __init__(self) -> None:
        self.seen_lessons: list[list[str]] = []

    async def next_action(
        self,
        goal: str,
        observations: list[dict[str, Any]],
        history: str = "",
        lessons: list[str] | None = None,
    ) -> dict[str, str]:
        self.seen_lessons.append(list(lessons or []))
        return {"action": "final", "answer": "完成"}


class _LessonClient(FakeJavaClient):
    async def active_lessons(
        self, authorization: str, layer: str = "reason"
    ) -> list[dict[str, Any]]:
        return [{"id": "l1", "text": "新建页面必须先 confirm_plan 再 generate_page。"}]


@pytest.mark.asyncio
async def test_reason_lessons_reach_the_decision() -> None:
    """规则必须真的进决策消息：否则「让 ReAct 变聪明」只是句口号。"""
    llm = _CapturingLlm()
    service = AgentService(_LessonClient(), llm)  # type: ignore[arg-type]
    run = await service.run(AgentRunRequest(goal="做个页面"), "Bearer user-token")

    assert run.status == "succeeded"
    assert llm.seen_lessons, "至少要有一次决策"
    assert llm.seen_lessons[0] == ["新建页面必须先 confirm_plan 再 generate_page。"]


@pytest.mark.asyncio
async def test_reason_lessons_are_skipped_when_off() -> None:
    """X-Lessons: off 必须连"取规则"都不做 —— 两臂对照要求两侧完全一致。"""
    llm = _CapturingLlm()
    service = AgentService(_LessonClient(), llm)  # type: ignore[arg-type]
    await service.stream(
        AgentRunRequest(goal="做个页面"), "Bearer user-token", lesson_mode="off"
    ).__anext__()

    async for _ in service.stream(
        AgentRunRequest(goal="做个页面"), "Bearer user-token", lesson_mode="off"
    ):
        pass
    assert all(not seen for seen in llm.seen_lessons)


@pytest.mark.asyncio
async def test_repair_page_runs_once_when_validation_fails() -> None:
    """校验没过要能自愈一次：过去 generate 完直接 final，错误看到了却没有出口。"""

    class _BrokenThenFixed(FakeJavaClient):
        repairs = 0

        async def generate_page(
            self,
            plan_id: str,
            authorization: str,
            page_id: str | None = None,
            page_schema: dict[str, Any] | None = None,
            module_id: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schema": {"elements": [{"id": "root", "type": "PageContainer"}]},
                "validated": False,
                "validation": {
                    "errors": [{"code": "CHILD_TYPE", "path": "/elementsMap/x", "message": "层级错了"}],
                    "warnings": [],
                },
                "repairRounds": 0,
                "truncated": False,
            }

        async def repair_page(
            self,
            page_schema: dict[str, Any],
            error_summary: str,
            authorization: str,
            page_id: str | None = None,
            module_id: str | None = None,
            timeout_seconds: float = 180.0,
        ) -> dict[str, Any]:
            _BrokenThenFixed.repairs += 1
            assert "CHILD_TYPE" in error_summary, "修复要把校验错误带过去"
            return {
                "schema": {"elements": [{"id": "root", "type": "PageContainer"}]},
                "validated": True,
                "validation": {"errors": [], "warnings": []},
            }

    # mode=create 走「强制动作」分支：那是最常用的一条路径，必须也能拿到修复机会
    service = AgentService(_BrokenThenFixed())  # type: ignore[arg-type]
    run = await service.run(
        AgentRunRequest(goal="做个页面", mode="create"), "Bearer user-token"
    )

    assert [step.tool for step in run.steps] == [
        "plan_page", "confirm_plan", "generate_page", "repair_page",
    ]
    assert _BrokenThenFixed.repairs == 1
    assert run.status == "succeeded"


@pytest.mark.asyncio
async def test_stream_emits_step_started_before_each_tool() -> None:
    """慢工具（plan 20s / generate 80s）开始前先发 step.started，避免界面长时间静默。"""
    events: list[dict[str, object]] = []
    service = AgentService(FakeJavaClient())  # type: ignore[arg-type]

    with progress_scope(events.append):
        async for _ in service.stream(
            AgentRunRequest(goal="做一个营收页面", mode="create"), "Bearer user-token"
        ):
            pass

    started = [event for event in events if event.get("type") == "step.started"]
    assert [event["tool"] for event in started] == [
        "plan_page",
        "confirm_plan",
        "generate_page",
    ]
    assert [event["index"] for event in started] == [1, 2, 3]
