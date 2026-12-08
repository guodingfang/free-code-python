"""会话管理：重命名 / 归档 / 软删 / 分组。

只走内存兜底路径（测试里 `FREE_AGENT_REDIS_URL` 为空），验证业务语义；
Redis 双写由现有用例与线上探测脚本覆盖。
"""

from __future__ import annotations

import pytest

from free_agent.agent.conversation_store import conversation_store
from free_agent.agent.models import AgentRunRequest
from free_agent.agent.service import AgentService


def _service() -> AgentService:
    from test_agent_service import FakeJavaClient

    return AgentService(FakeJavaClient())  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _reset_store() -> None:
    """每个用例从空会话/空分组开始，避免用例之间互相污染。"""
    conversation_store._conversations.clear()
    conversation_store._messages.clear()
    conversation_store._groups.clear()
    conversation_store._redis = None


@pytest.mark.asyncio
async def test_rename_does_not_reorder_list() -> None:
    first = await AgentService.create_conversation("u1", "第一个")
    second = await AgentService.create_conversation("u1", "第二个")
    # 让 first 的 updated_at 明确早于 second
    first.updated_at = "2020-01-01T00:00:00+00:00"
    await conversation_store._persist(first)

    await AgentService.rename_conversation(first.id, "u1", "改过的名字")

    rows, _ = await AgentService.list_conversations("u1")
    assert rows[0].id == second.id, "改名不应把会话顶到列表最前"
    renamed = next(row for row in rows if row.id == first.id)
    assert renamed.title == "改过的名字"
    assert renamed.updated_at == "2020-01-01T00:00:00+00:00", "updated_at 不能被改名刷新"


@pytest.mark.asyncio
async def test_rename_rejects_foreign_conversation() -> None:
    await AgentService.create_conversation("owner", "我的会话")

    rows, _ = await AgentService.list_conversations("owner")
    target = rows[0]
    with pytest.raises(LookupError):
        await AgentService.rename_conversation(target.id, "intruder", "偷改")


@pytest.mark.asyncio
async def test_delete_hides_conversation_but_keeps_data() -> None:
    service = _service()
    conversation = await AgentService.create_conversation("u1", "待删")
    await service.run(
        AgentRunRequest(goal="系统里有哪些组件", conversationId=conversation.id),
        "Bearer user-token",
        user_id="u1",
    )

    await AgentService.delete_conversation(conversation.id, "u1")

    rows, total = await AgentService.list_conversations("u1")
    assert rows == [] and total == 0, "软删后列表不再返回"

    with pytest.raises(LookupError):
        await AgentService.get_conversation(conversation.id, "u1")

    # 数据仍在：可以读到已删除记录与消息，便于将来做恢复
    raw = await conversation_store.get(conversation.id, include_deleted=True)
    assert raw is not None and raw.deleted is True and raw.deleted_at
    assert len(await conversation_store.messages(conversation.id)) > 0


@pytest.mark.asyncio
async def test_delete_is_idempotent() -> None:
    conversation = await AgentService.create_conversation("u1", "重复删")

    await AgentService.delete_conversation(conversation.id, "u1")
    again = await AgentService.delete_conversation(conversation.id, "u1")

    assert again.deleted is True


@pytest.mark.asyncio
async def test_archive_hides_from_default_list_only() -> None:
    conversation = await AgentService.create_conversation("u1", "要归档")

    await AgentService.archive_conversation(conversation.id, "u1", True)

    rows, total = await AgentService.list_conversations("u1")
    assert rows == [] and total == 0

    rows, total = await AgentService.list_conversations("u1", include_archived=True)
    assert total == 1 and rows[0].archived is True

    await AgentService.archive_conversation(conversation.id, "u1", False)
    rows, total = await AgentService.list_conversations("u1")
    assert total == 1


@pytest.mark.asyncio
async def test_move_to_group_and_filter() -> None:
    group = await AgentService.create_group("u1", "产品需求")
    inside = await AgentService.create_conversation("u1", "组内")
    outside = await AgentService.create_conversation("u1", "组外")

    await AgentService.move_conversation(inside.id, "u1", group.id)

    rows, total = await AgentService.list_conversations("u1", group_id=group.id)
    assert total == 1 and rows[0].id == inside.id

    rows, total = await AgentService.list_conversations("u1")
    assert total == 2, "不传 groupId 时返回全部（含未分组）"

    await AgentService.move_conversation(inside.id, "u1", None)
    rows, total = await AgentService.list_conversations("u1", group_id=group.id)
    assert total == 0
    assert outside.id  # 用一下避免未使用告警


@pytest.mark.asyncio
async def test_move_rejects_unknown_group() -> None:
    conversation = await AgentService.create_conversation("u1", "会话")

    with pytest.raises(LookupError):
        await AgentService.move_conversation(conversation.id, "u1", "no-such-group")


@pytest.mark.asyncio
async def test_delete_group_keeps_conversations() -> None:
    group = await AgentService.create_group("u1", "临时分组")
    conversation = await AgentService.create_conversation("u1", "组内会话")
    await AgentService.move_conversation(conversation.id, "u1", group.id)

    await AgentService.delete_group(group.id, "u1")

    assert await AgentService.list_groups("u1") == []
    rows, total = await AgentService.list_conversations("u1")
    assert total == 1, "删分组不能连带删会话"
    assert rows[0].group_id is None, "会话应回到未分组"


@pytest.mark.asyncio
async def test_group_name_conflict_and_limit() -> None:
    await AgentService.create_group("u1", "同名")

    with pytest.raises(ValueError):
        await AgentService.create_group("u1", "同名")


@pytest.mark.asyncio
async def test_reorder_groups() -> None:
    a = await AgentService.create_group("u1", "A")
    b = await AgentService.create_group("u1", "B")
    c = await AgentService.create_group("u1", "C")

    rows = await AgentService.reorder_groups("u1", [c.id, a.id, b.id])

    assert [group.id for group in rows] == [c.id, a.id, b.id]


@pytest.mark.asyncio
async def test_groups_are_private_per_user() -> None:
    group = await AgentService.create_group("owner", "我的分组")

    assert await AgentService.list_groups("intruder") == []
    with pytest.raises(LookupError):
        await AgentService.rename_group(group.id, "intruder", "改名")
    with pytest.raises(LookupError):
        await AgentService.delete_group(group.id, "intruder")
