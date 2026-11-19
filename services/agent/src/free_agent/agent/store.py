import json
import logging
from datetime import datetime
from typing import Any

import redis.asyncio as redis

from free_agent.agent.models import AgentRun

logger = logging.getLogger(__name__)

TTL_SECONDS = 30 * 24 * 60 * 60


class RunStore:
    """AgentRun persistence and per-user history.

    Redis stores one key per run and a ZSET per user for history. In-memory
    fallback keeps tests/local development usable. This is Agent state only.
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
            owner = run.user_id or "anonymous"
            index_key = f"free-agent:runs:user:{owner}"
            await self._redis.zadd(index_key, {run.id: _score(run)})
            await self._redis.expire(index_key, TTL_SECONDS)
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

    async def list(
        self,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
    ) -> tuple[list[AgentRun], int]:
        owner = user_id or "anonymous"
        if self._redis is not None:
            try:
                ids = await self._redis.zrevrange(f"free-agent:runs:user:{owner}", 0, -1)
                runs: list[AgentRun] = []
                for run_id in ids:
                    run = await self.get(str(run_id))
                    if run is not None and (not status or run.status == status):
                        runs.append(run)
                total = len(runs)
                start = (page - 1) * page_size
                return runs[start:start + page_size], total
            except Exception as exc:  # noqa: BLE001
                logger.warning("AgentRun Redis 列表失败: %s", exc)
        runs = [
            run
            for run in self._runs.values()
            if (run.user_id or "anonymous") == owner
            and (not status or run.status == status)
        ]
        runs.sort(key=lambda item: item.created_at or "", reverse=True)
        total = len(runs)
        start = (page - 1) * page_size
        return runs[start:start + page_size], total


def _score(run: AgentRun) -> float:
    if not run.created_at:
        return 0
    try:
        return datetime.fromisoformat(run.created_at).timestamp()
    except ValueError:
        return 0


run_store = RunStore()
