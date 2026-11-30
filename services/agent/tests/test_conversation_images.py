"""会话消息里的参考图元数据快照。

刷新页面 / 换设备后，前端要靠 `messages[].images` 恢复缩略图，
所以元数据必须在**写入时**抓成快照（图片 7 天后会从 free-ai 消失）。
"""

from __future__ import annotations

from typing import Any

import pytest

from free_agent.agent.conversation_store import conversation_store
from free_agent.agent.models import AgentRunRequest
from free_agent.agent.service import AgentService


class _Llm:
    enabled = True

    async def next_action(
        self,
        goal: str,
        observations: list[dict[str, Any]],
        history: str = "",
        lessons: list[str] | None = None,
    ) -> dict[str, str]:
        return {"action": "final", "answer": "完成"}


class _Java:
    """只实现本用例需要的两个方法。"""

    def __init__(self, details: dict[str, dict[str, Any] | None]) -> None:
        self.details = details
        self.asked: list[str] = []

    async def get_image_detail(
        self, image_id: str, authorization: str
    ) -> dict[str, Any] | None:
        self.asked.append(image_id)
        return self.details.get(image_id)


@pytest.fixture(autouse=True)
def _reset() -> None:
    conversation_store._conversations.clear()
    conversation_store._messages.clear()
    conversation_store._groups.clear()
    conversation_store._redis = None


@pytest.mark.asyncio
async def test_message_carries_image_metadata_snapshot() -> None:
    java = _Java(
        {
            "img-1": {
                "imageId": "img-1",
                "filename": "出清方案管理.png",
                "contentType": "image/png",
                "size": "546229",
                "width": 3840,
                "height": 2160,
                "expiresAt": "2026-11-27 09:15:06",
            }
        }
    )
    service = AgentService(java, _Llm())  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("u1", "带图会话")

    await service.run(
        AgentRunRequest(
            goal="按这张截图生成页面",
            conversationId=conversation.id,
            imageIds=["img-1"],
        ),
        "Bearer user-token",
        user_id="u1",
    )

    detail = await AgentService.get_conversation(conversation.id, "u1")
    user_message = next(m for m in detail.messages if m.role == "user")

    assert user_message.image_ids == ["img-1"], "内部去重依据仍要保留"
    assert len(user_message.images) == 1
    image = user_message.images[0]
    assert image.image_id == "img-1"
    assert image.filename == "出清方案管理.png"
    assert image.width == 3840
    assert image.height == 2160
    assert image.expires_at == "2026-11-27 09:15:06"


@pytest.mark.asyncio
async def test_missing_image_detail_keeps_id_only() -> None:
    """图片已过期（1100）或 free-ai 不可用时，消息只留 id，不报错。"""
    java = _Java({})  # 所有 id 都查不到
    service = AgentService(java, _Llm())  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("u1", "过期图会话")

    run = await service.run(
        AgentRunRequest(
            goal="按这张截图改", conversationId=conversation.id, imageIds=["gone"]
        ),
        "Bearer user-token",
        user_id="u1",
    )

    assert run.status == "succeeded", "元数据缺失不该让 run 失败"
    detail = await AgentService.get_conversation(conversation.id, "u1")
    user_message = next(m for m in detail.messages if m.role == "user")
    assert [i.image_id for i in user_message.images] == ["gone"]
    assert user_message.images[0].filename is None


@pytest.mark.asyncio
async def test_run_records_image_ids() -> None:
    """「查看这一轮结果」时也能拿到当轮配图。"""
    java = _Java({"img-9": {"imageId": "img-9", "filename": "x.png"}})
    service = AgentService(java, _Llm())  # type: ignore[arg-type]

    run = await service.run(
        AgentRunRequest(goal="看图生成", imageIds=["img-9"]),
        "Bearer user-token",
        user_id="u1",
    )

    assert run.image_ids == ["img-9"]


@pytest.mark.asyncio
async def test_detail_serializes_images_as_camel_case() -> None:
    """对外输出用驼峰（与 free-ai AiImageVO 一致），其余字段保持 snake_case。"""
    java = _Java({"i1": {"imageId": "i1", "filename": "a.png", "expiresAt": "2026-12-01 00:00:00"}})
    service = AgentService(java, _Llm())  # type: ignore[arg-type]
    conversation = await AgentService.create_conversation("u1", "驼峰")

    await service.run(
        AgentRunRequest(goal="看图", conversationId=conversation.id, imageIds=["i1"]),
        "Bearer user-token",
        user_id="u1",
    )

    detail = await AgentService.get_conversation(conversation.id, "u1")
    payload = detail.model_dump(by_alias=True)
    message = next(m for m in payload["messages"] if m["role"] == "user")

    assert message["image_ids"] == ["i1"]
    assert message["images"][0]["imageId"] == "i1"
    assert message["images"][0]["expiresAt"] == "2026-12-01 00:00:00"
    # 消息自身的字段名不能被别名机制带跑
    assert "conversation_id" in message
    assert "created_at" in message
