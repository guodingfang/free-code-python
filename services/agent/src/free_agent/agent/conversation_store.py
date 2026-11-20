import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as redis

from free_agent.agent.models import (
    AgentConversation,
    AgentConversationGroup,
    AgentMessage,
    AgentMessageImage,
)

logger = logging.getLogger(__name__)

TTL_SECONDS = 30 * 24 * 60 * 60
MAX_MESSAGES = 100
# 每用户分组上限：分组是整理工具，不该被当成无限列表用。
MAX_GROUPS_PER_USER = 50


class ConversationStore:
    def __init__(self) -> None:
        self._conversations: dict[str, AgentConversation] = {}
        self._messages: dict[str, list[AgentMessage]] = {}
        self._groups: dict[str, AgentConversationGroup] = {}
        self._redis: redis.Redis | None = None

    def configure(self, redis_url: str) -> None:
        if redis_url:
            self._redis = redis.from_url(redis_url, decode_responses=True)  # type: ignore[no-untyped-call]

    async def create(
        self, user_id: str, title: str = "", page_id: str | None = None
    ) -> AgentConversation:
        now = datetime.now(UTC).isoformat()
        conversation = AgentConversation(
            id=str(uuid.uuid4()),
            user_id=user_id,
            title=title or "新会话",
            page_id=page_id,
            created_at=now,
            updated_at=now,
        )
        await self.save(conversation)
        return conversation

    async def save(self, conversation: AgentConversation) -> None:
        self._conversations[conversation.id] = conversation
        if self._redis is None:
            return
        try:
            await self._redis.set(
                f"free-agent:conversation:{conversation.id}",
                conversation.model_dump_json(),
                ex=TTL_SECONDS,
            )
            await self._redis.zadd(
                f"free-agent:conversations:user:{conversation.user_id or 'anonymous'}",
                {conversation.id: _score(conversation.updated_at)},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AgentConversation Redis 写入失败: %s", exc)

    async def get(
        self, conversation_id: str, include_deleted: bool = False
    ) -> AgentConversation | None:
        conversation = await self._load(conversation_id)
        if conversation is None:
            return None
        if conversation.deleted and not include_deleted:
            return None
        return conversation

    async def _load(self, conversation_id: str) -> AgentConversation | None:
        """读原始记录，不看 deleted 标记（内部用：改名/恢复要能拿到已软删的会话）。"""
        if self._redis is not None:
            try:
                raw = await self._redis.get(f"free-agent:conversation:{conversation_id}")
                if raw:
                    return AgentConversation.model_validate(json.loads(raw))
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversation Redis 读取失败: %s", exc)
        return self._conversations.get(conversation_id)

    async def rename(self, conversation_id: str, title: str) -> AgentConversation | None:
        """改名。

        刻意不动 updated_at：列表按 updated_at 倒序，改名不应把会话顶到最前面。
        """
        conversation = await self.get(conversation_id)
        if conversation is None:
            return None
        conversation.title = title
        await self._persist(conversation)
        return conversation

    async def archive(
        self, conversation_id: str, archived: bool
    ) -> AgentConversation | None:
        conversation = await self.get(conversation_id)
        if conversation is None:
            return None
        conversation.archived = archived
        await self._persist(conversation)
        return conversation

    async def move(
        self, conversation_id: str, group_id: str | None
    ) -> AgentConversation | None:
        conversation = await self.get(conversation_id)
        if conversation is None:
            return None
        conversation.group_id = group_id
        await self._persist(conversation)
        return conversation

    async def soft_delete(self, conversation_id: str) -> AgentConversation | None:
        """软删：置标记并保留数据，重复调用幂等。"""
        conversation = await self._load(conversation_id)
        if conversation is None:
            return None
        if not conversation.deleted:
            conversation.deleted = True
            conversation.deleted_at = datetime.now(UTC).isoformat()
            await self._persist(conversation)
        return conversation

    async def _persist(self, conversation: AgentConversation) -> None:
        """写回记录与用户索引，但不重新计算消息活跃度。

        与 save() 的区别：save() 会刷新 ZSET score（用于「有新消息→置顶」），
        整理类操作（改名/归档/移动/软删）不该改变排序，所以只覆盖字段。
        """
        self._conversations[conversation.id] = conversation
        if self._redis is None:
            return
        try:
            await self._redis.set(
                f"free-agent:conversation:{conversation.id}",
                conversation.model_dump_json(),
                ex=TTL_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AgentConversation Redis 写入失败: %s", exc)

    async def list_conversations(
        self,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
        group_id: str | None = None,
        include_archived: bool = False,
    ) -> tuple[list[AgentConversation], int]:
        owner = user_id or "anonymous"
        rows = await self._all_for_user(owner)
        # 先过滤再分页：否则 total 会把已删/已归档的也算进去，前端分页器算错。
        rows = [
            item
            for item in rows
            if not item.deleted
            and (include_archived or not item.archived)
            and (group_id is None or item.group_id == group_id)
        ]
        total = len(rows)
        start = (page - 1) * page_size
        return rows[start:start + page_size], total

    async def _all_for_user(self, owner: str) -> list[AgentConversation]:
        if self._redis is not None:
            try:
                ids = await self._redis.zrevrange(
                    f"free-agent:conversations:user:{owner}", 0, -1
                )
                rows: list[AgentConversation] = []
                for conversation_id in ids:
                    item = await self._load(str(conversation_id))
                    if item is not None and (item.user_id or "anonymous") == owner:
                        rows.append(item)
                return rows
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversation Redis 列表失败: %s", exc)
        rows = [item for item in self._conversations.values() if item.user_id == owner]
        rows.sort(key=lambda item: item.updated_at, reverse=True)
        return rows

    async def add_message(self, message: AgentMessage) -> None:
        self._messages.setdefault(message.conversation_id, []).append(message)
        if self._redis is None:
            return
        try:
            key = f"free-agent:conversation:{message.conversation_id}:messages"
            await self._redis.rpush(key, message.model_dump_json())  # type: ignore[misc]
            await self._redis.ltrim(key, -MAX_MESSAGES, -1)  # type: ignore[misc]
            await self._redis.expire(key, TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("AgentMessage Redis 写入失败: %s", exc)

    async def messages(self, conversation_id: str) -> list[AgentMessage]:
        if self._redis is not None:
            try:
                raw = await self._redis.lrange(
                    f"free-agent:conversation:{conversation_id}:messages", 0, -1
                )  # type: ignore[misc]
                if raw:
                    return [AgentMessage.model_validate(json.loads(item)) for item in raw]
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentMessage Redis 读取失败: %s", exc)
        return list(self._messages.get(conversation_id, []))

    async def append(        self,
        conversation_id: str,
        run_id: str | None,
        role: str,
        content: str,
        kind: str | None = None,
        summary: dict[str, Any] | None = None,
        run_status: str | None = None,
        image_ids: list[str] | None = None,
        images: list[AgentMessageImage] | None = None,
    ) -> AgentMessage:
        message = AgentMessage(
            id=str(uuid.uuid4()),
            conversation_id=conversation_id,
            run_id=run_id,
            role=role,
            content=content,
            created_at=datetime.now(UTC).isoformat(),
            kind=kind,
            summary=summary,
            run_status=run_status,
            image_ids=list(image_ids or []),
            images=list(images or []),
        )
        await self.add_message(message)
        conversation = await self.get(conversation_id)
        if conversation is not None:
            conversation.updated_at = message.created_at
            if run_id:
                conversation.last_run_id = run_id
            await self.save(conversation)
        return message

    # ---------------------------------------------------------------- 分组
    #
    # 分组是独立实体（用户私有、一级），与会话分开存：
    #   free-agent:conversation-group:{groupId}         JSON
    #   free-agent:conversation-groups:user:{userId}    ZSET member=groupId, score=sort_order
    # 会话只持有 group_id，删除分组时把会话的 group_id 置空——绝不连带删会话。

    async def create_group(self, user_id: str, name: str) -> AgentConversationGroup:
        existing = await self.list_groups(user_id)
        if len(existing) >= MAX_GROUPS_PER_USER:
            raise ValueError(f"分组数量已达上限（{MAX_GROUPS_PER_USER} 个）")
        if any(group.name == name for group in existing):
            raise ValueError("同名分组已存在")
        now = datetime.now(UTC).isoformat()
        group = AgentConversationGroup(
            id=str(uuid.uuid4()),
            user_id=user_id,
            name=name,
            sort_order=(max((g.sort_order for g in existing), default=-1) + 1),
            created_at=now,
            updated_at=now,
        )
        await self._save_group(group)
        return group

    async def list_groups(self, user_id: str) -> list[AgentConversationGroup]:
        owner = user_id or "anonymous"
        if self._redis is not None:
            try:
                ids = await self._redis.zrange(
                    f"free-agent:conversation-groups:user:{owner}", 0, -1
                )
                rows: list[AgentConversationGroup] = []
                for group_id in ids:
                    raw = await self._redis.get(
                        f"free-agent:conversation-group:{group_id}"
                    )
                    if raw:
                        group = AgentConversationGroup.model_validate(json.loads(raw))
                        if group.user_id == owner:
                            rows.append(group)
                return rows
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversationGroup Redis 列表失败: %s", exc)
        rows = [g for g in self._groups.values() if g.user_id == owner]
        rows.sort(key=lambda g: g.sort_order)
        return rows

    async def get_group(
        self, group_id: str, user_id: str
    ) -> AgentConversationGroup | None:
        group = await self._load_group(group_id)
        if group is None or group.user_id != user_id:
            return None
        return group

    async def _load_group(self, group_id: str) -> AgentConversationGroup | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(f"free-agent:conversation-group:{group_id}")
                if raw:
                    return AgentConversationGroup.model_validate(json.loads(raw))
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversationGroup Redis 读取失败: %s", exc)
        return self._groups.get(group_id)

    async def rename_group(
        self, group_id: str, user_id: str, name: str
    ) -> AgentConversationGroup | None:
        group = await self.get_group(group_id, user_id)
        if group is None:
            return None
        if any(
            other.name == name and other.id != group_id
            for other in await self.list_groups(user_id)
        ):
            raise ValueError("同名分组已存在")
        group.name = name
        group.updated_at = datetime.now(UTC).isoformat()
        await self._save_group(group)
        return group

    async def reorder_groups(
        self, user_id: str, ids: list[str]
    ) -> list[AgentConversationGroup]:
        """按传入顺序整体重排。必须列出该用户的全部或部分分组 id。"""
        groups = {group.id: group for group in await self.list_groups(user_id)}
        unknown = [gid for gid in ids if gid not in groups]
        if unknown:
            raise LookupError(f"分组不存在: {unknown[0]}")
        now = datetime.now(UTC).isoformat()
        for index, group_id in enumerate(ids):
            group = groups[group_id]
            group.sort_order = index
            group.updated_at = now
            await self._save_group(group)
        return await self.list_groups(user_id)

    async def delete_group(
        self, group_id: str, user_id: str
    ) -> list[AgentConversation]:
        """删分组并把其下会话移回未分组，返回被移动的会话。"""
        group = await self.get_group(group_id, user_id)
        if group is None:
            raise LookupError("分组不存在")
        moved: list[AgentConversation] = []
        for conversation in await self._all_for_user(user_id or "anonymous"):
            if conversation.group_id == group_id:
                conversation.group_id = None
                await self._persist(conversation)
                moved.append(conversation)
        if self._redis is not None:
            try:
                await self._redis.delete(f"free-agent:conversation-group:{group_id}")
                await self._redis.zrem(
                    f"free-agent:conversation-groups:user:{user_id or 'anonymous'}",
                    group_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversationGroup Redis 删除失败: %s", exc)
        self._groups.pop(group_id, None)
        return moved

    async def _save_group(self, group: AgentConversationGroup) -> None:
        self._groups[group.id] = group
        if self._redis is None:
            return
        try:
            await self._redis.set(
                f"free-agent:conversation-group:{group.id}",
                group.model_dump_json(),
                ex=TTL_SECONDS,
            )
            await self._redis.zadd(
                f"free-agent:conversation-groups:user:{group.user_id or 'anonymous'}",
                {group.id: group.sort_order},
            )
            # 分组的 ZSET 也要有过期时间，否则用户索引会永久残留（成员键本身有 TTL）。
            await self._redis.expire(
                f"free-agent:conversation-groups:user:{group.user_id or 'anonymous'}",
                TTL_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AgentConversationGroup Redis 写入失败: %s", exc)


def _score(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0


conversation_store = ConversationStore()
