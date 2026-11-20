import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as redis

from free_agent.agent.models import AgentConversation, AgentMessage

logger = logging.getLogger(__name__)

TTL_SECONDS = 30 * 24 * 60 * 60
MAX_MESSAGES = 100


class ConversationStore:
    def __init__(self) -> None:
        self._conversations: dict[str, AgentConversation] = {}
        self._messages: dict[str, list[AgentMessage]] = {}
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

    async def get(self, conversation_id: str) -> AgentConversation | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(f"free-agent:conversation:{conversation_id}")
                if raw:
                    return AgentConversation.model_validate(json.loads(raw))
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversation Redis 读取失败: %s", exc)
        return self._conversations.get(conversation_id)

    async def list_conversations(
        self, user_id: str, page: int = 1, page_size: int = 20
    ) -> tuple[list[AgentConversation], int]:
        owner = user_id or "anonymous"
        if self._redis is not None:
            try:
                ids = await self._redis.zrevrange(
                    f"free-agent:conversations:user:{owner}", 0, -1
                )
                rows: list[AgentConversation] = []
                for conversation_id in ids:
                    item = await self.get(str(conversation_id))
                    if item is not None:
                        rows.append(item)
                total = len(rows)
                start = (page - 1) * page_size
                return rows[start:start + page_size], total
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentConversation Redis 列表失败: %s", exc)
        rows = [item for item in self._conversations.values() if item.user_id == owner]
        rows.sort(key=lambda item: item.updated_at, reverse=True)
        total = len(rows)
        start = (page - 1) * page_size
        return rows[start:start + page_size], total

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

    async def append(
        self,
        conversation_id: str,
        run_id: str | None,
        role: str,
        content: str,
        kind: str | None = None,
        summary: dict[str, Any] | None = None,
        run_status: str | None = None,
        image_ids: list[str] | None = None,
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
        )
        await self.add_message(message)
        conversation = await self.get(conversation_id)
        if conversation is not None:
            conversation.updated_at = message.created_at
            if run_id:
                conversation.last_run_id = run_id
            await self.save(conversation)
        return message


def _score(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0


conversation_store = ConversationStore()
