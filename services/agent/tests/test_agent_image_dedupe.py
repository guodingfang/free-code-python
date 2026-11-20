"""参考图去重：反复调整时不重复为同一张图付 token。

规则：
- 同一会话里**已成功**用过的 imageId，后续轮次默认不再发给 Java；
- ``resendImages=true`` 强制重发（例如「完全按截图重新生成」）；
- 失败的轮次不算「用过」—— 图没被用起来，重试时还得给。

背景：每次生成都会把图片转 base64 塞进 prompt（约 2k tokens/张）。
用户「一次生成后反复调整」时，若每轮都重发，token 会成倍增长，
而上一轮产出的 schema 已经在上下文里，图的信息不必重复付费。
"""

from typing import Any

import pytest

from free_agent.agent.models import AgentMessage, AgentRunRequest
from free_agent.agent.service import AgentService, _already_seen_images, _history_line
from free_agent.clients.java import JavaToolError

# 至少要有一个元素：空 elements 会被 _empty_page_reason 判成「页面生成结果为空」，
# run 直接 failed，测试就跑不到去重逻辑了
_SCHEMA_ELEMENT = {"id": "e1", "type": "Title", "props": {"content": "测试"}}
SCHEMA: dict[str, Any] = {
    "pageId": "p1",
    "elements": [_SCHEMA_ELEMENT],
    "elementsMap": {"e1": _SCHEMA_ELEMENT},
    "apis": {},
    "dicts": {},
    "variables": [],
    "config": {},
}


class RecordingClient:
    """记录每次生成类调用收到的 image_ids；可指定第 N 次调用失败。"""

    def __init__(self, fail_on_call: int | None = None) -> None:
        self.image_ids_seen: list[list[str]] = []
        self._fail_on_call = fail_on_call

    def _record(self, image_ids: list[str] | None) -> None:
        self.image_ids_seen.append(list(image_ids or []))
        if self._fail_on_call is not None and len(self.image_ids_seen) == self._fail_on_call:
            # 1100 不是瞬态错误，不会触发重试，run 直接失败
            raise JavaToolError(1100, "图片不存在或已过期，请重新上传")

    async def modify_page(
        self,
        goal: str,
        page_schema: dict[str, Any],
        authorization: str,
        page_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._record(kwargs.get("image_ids"))
        return {
            "schema": dict(page_schema),
            "validated": True,
            "validation": {"errors": [], "warnings": []},
        }

    async def plan_page(
        self, goal: str, authorization: str, page_id: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self._record(kwargs.get("image_ids"))
        return {
            "planId": "plan-1",
            "summary": "ok",
            "confidence": "high",
            "sections": [],
            "citations": [],
            "openQuestions": [],
            "risks": [],
        }

    async def confirm_plan(
        self, plan_id: str, plan: dict[str, Any], authorization: str, **kwargs: Any
    ) -> dict[str, Any]:
        return {"planId": plan_id, "status": "confirmed"}

    async def generate_page(
        self,
        plan_id: str,
        authorization: str,
        page_id: str | None = None,
        page_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._record(kwargs.get("image_ids"))
        return {
            "schema": SCHEMA,
            "validated": True,
            "validation": {"errors": [], "warnings": []},
        }

    async def aclose(self) -> None:
        return None


async def _run(service: AgentService, conversation_id: str, goal: str, **kwargs: Any):
    request = AgentRunRequest(
        goal=goal,
        mode="modify",
        conversationId=conversation_id,
        pageSchema=SCHEMA,
        **kwargs,
    )
    return await service.run(request, "Bearer user-token")


@pytest.mark.asyncio
async def test_same_conversation_skips_already_used_image() -> None:
    client = RecordingClient()
    service = AgentService(client)  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("7", "图片调整")

    await _run(service, conversation.id, "按截图生成", imageIds=["img-1"])
    await _run(service, conversation.id, "把表格列宽调窄", imageIds=["img-1"])

    assert client.image_ids_seen[0] == ["img-1"]  # 首轮带图
    assert client.image_ids_seen[1] == []          # 调整轮不再重复付钱


@pytest.mark.asyncio
async def test_resend_images_forces_resend() -> None:
    client = RecordingClient()
    service = AgentService(client)  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("7", "强制重发")

    await _run(service, conversation.id, "按截图生成", imageIds=["img-1"])
    await _run(
        service, conversation.id, "完全按截图重新生成", imageIds=["img-1"], resendImages=True
    )

    assert client.image_ids_seen[1] == ["img-1"]


@pytest.mark.asyncio
async def test_failed_run_does_not_count_image_as_used() -> None:
    # 第 1 次调用就失败：图没被用起来，下一次必须还带着
    client = RecordingClient(fail_on_call=1)
    service = AgentService(client)  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("7", "失败重试")

    failed = await _run(service, conversation.id, "按截图生成", imageIds=["img-1"])
    assert failed.status == "failed"

    client._fail_on_call = None
    await _run(service, conversation.id, "再试一次", imageIds=["img-1"])

    assert client.image_ids_seen[1] == ["img-1"]


@pytest.mark.asyncio
async def test_run_without_conversation_always_sends() -> None:
    client = RecordingClient()
    service = AgentService(client)  # type: ignore[arg-type]

    request = AgentRunRequest(
        goal="按截图生成", mode="modify", pageSchema=SCHEMA, imageIds=["img-1"]
    )
    await service.run(request, "Bearer user-token")

    # 没有会话就无从判断"用过"，每次都发
    assert client.image_ids_seen[0] == ["img-1"]


def test_already_seen_images_only_counts_succeeded_runs() -> None:
    messages = [
        AgentMessage(
            id="u1", conversation_id="c1", run_id="r1", role="user",
            content="按图生成", created_at="t", image_ids=["img-ok"],
        ),
        AgentMessage(
            id="a1", conversation_id="c1", run_id="r1", role="assistant",
            content="done", created_at="t", run_status="succeeded",
        ),
        AgentMessage(
            id="u2", conversation_id="c1", run_id="r2", role="user",
            content="失败了那次", created_at="t", image_ids=["img-failed"],
        ),
        AgentMessage(
            id="a2", conversation_id="c1", run_id="r2", role="assistant",
            content="boom", created_at="t", run_status="failed",
        ),
    ]

    seen = _already_seen_images(messages)

    assert seen == {"img-ok"}
    assert "img-failed" not in seen


def test_history_line_marks_turns_with_images() -> None:
    with_images = AgentMessage(
        id="u1", conversation_id="c1", role="user", content="按截图改",
        created_at="t", image_ids=["img-1"],
    )
    without = AgentMessage(
        id="u2", conversation_id="c1", role="user", content="再改一下",
        created_at="t",
    )

    # 历史是纯文本：没有标记的话，后续调整轮模型不知道"有截图可依"
    assert "附带参考图" in _history_line(with_images)
    assert "附带参考图" not in _history_line(without)


@pytest.mark.asyncio
async def test_history_carries_image_marker_into_next_turn() -> None:
    client = RecordingClient()
    service = AgentService(client)  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("7", "历史标记")

    await _run(service, conversation.id, "按截图生成", imageIds=["img-1"])

    from free_agent.agent.conversation_store import conversation_store

    messages = await conversation_store.messages(conversation.id)
    user_messages = [item for item in messages if item.role == "user"]
    assert user_messages[0].image_ids == ["img-1"]
