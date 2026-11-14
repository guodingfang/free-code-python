import json
import logging
from typing import Any

import redis.asyncio as redis

from app.agent.models import AgentRun

logger = logging.getLogger(__name__)

TTL_SECONDS = 24 * 60 * 60


class RunStore:
    """AgentRun persistence.

    Redis is used when configured; otherwise an in-memory store keeps tests and
    local development usable. This is Agent state only, never business data.
    """

    def __init__(self) -> None:
        self._runs: dict[str, AgentRun] = {}
        self._redis: redis.Redis | None = None

    def configure(self, redis_url: str) -> None:
        if redis_url:
            self._redis = redis.from_url(redis_url, decode_responses=True)  # type: ignore[no-untyped-call]

    async def save(self, run: AgentRun) -> None:
        self._runs[run.id] = run
        if self._redis is None:
            return
        try:
            await self._redis.set(
                f"free-agent:run:{run.id}", run.model_dump_json(), ex=TTL_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - state persistence must not break runs
            logger.warning("AgentRun Redis 写入失败: %s", exc)

    async def get(self, run_id: str) -> AgentRun | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(f"free-agent:run:{run_id}")
                if raw:
                    data: dict[str, Any] = json.loads(raw)
                    return AgentRun.model_validate(data)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentRun Redis 读取失败: %s", exc)
        return self._runs.get(run_id)


run_store = RunStore()
