import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

import redis.asyncio as redis
from fastapi import status

from free_agent.api.envelope import AgentApiError

logger = logging.getLogger(__name__)

# ZSET：member = 本次 run 的随机 token，score = 该 token 的过期时间戳（毫秒）。
# 与 free-ai 的 ai:lock:stream:{userId} 同一套思路，但这里是 Agent 入口的闸门：
# 超限的请求在进入 Agent 循环之前就被拒绝，不会先建 run 再失败。
_KEY_TEMPLATE = "free-agent:lock:run:{user}"

_ACQUIRE_SCRIPT = """
local kind = redis.call('type', KEYS[1])
local name = type(kind) == 'table' and kind['ok'] or tostring(kind)
if name ~= 'zset' and name ~= 'none' then
  redis.call('del', KEYS[1])
end
redis.call('zremrangebyscore', KEYS[1], '-inf', ARGV[2])
local inflight = redis.call('zcard', KEYS[1])
if inflight >= tonumber(ARGV[3]) then return -2 end
redis.call('zadd', KEYS[1], tonumber(ARGV[2]) + tonumber(ARGV[4]), ARGV[1])
redis.call('pexpire', KEYS[1], ARGV[4])
return 1
"""

_RENEW_SCRIPT = """
if not redis.call('zscore', KEYS[1], ARGV[1]) then return 0 end
redis.call('zadd', KEYS[1], tonumber(ARGV[2]) + tonumber(ARGV[3]), ARGV[1])
redis.call('pexpire', KEYS[1], ARGV[3])
return 1
"""

_RELEASE_SCRIPT = "return redis.call('zrem', KEYS[1], ARGV[1])"


@dataclass(frozen=True)
class RunSlot:
    """一次占位。backend 决定释放时该走 Redis 还是进程内计数。"""

    user_id: str
    token: str
    backend: str


def _now_ms() -> int:
    return int(time.time() * 1000)


class RunLimiter:
    """单用户并发 Agent 任务上限。

    Redis 是首选实现（多副本共享）；未配置或运行期出错时退化为进程内计数，
    保证单实例仍然有上限，而不是彻底放开。超过上限直接返回 429 + 1200，不排队：
    一个 run 往往持续数分钟，排队只会让用户干等。
    """

    def __init__(self) -> None:
        self._redis: redis.Redis | None = None
        self._limit = 3
        self._ttl_ms = 900_000
        # 进程内兜底：user -> {token: 过期时间戳(ms)}
        self._local: dict[str, dict[str, float]] = {}
        self._local_lock = asyncio.Lock()

    def configure(self, redis_url: str, limit: int, ttl_seconds: int) -> None:
        self._limit = max(1, int(limit))
        self._ttl_ms = max(1000, int(ttl_seconds) * 1000)
        if redis_url:
            self._redis = redis.from_url(redis_url, decode_responses=True)  # type: ignore[no-untyped-call]
        else:
            logger.warning(
                "FREE_AGENT_REDIS_URL 未配置：Agent 并发上限按单进程计算（多副本会各自放行 %s 个）",
                self._limit,
            )

    @property
    def limit(self) -> int:
        return self._limit

    async def acquire(self, user_id: str) -> RunSlot:
        token = str(uuid.uuid4())
        owner = user_id or "anonymous"
        if self._redis is not None:
            try:
                result = await self._redis.eval(  # type: ignore[misc]
                    _ACQUIRE_SCRIPT,
                    1,
                    _KEY_TEMPLATE.format(user=owner),
                    token,
                    str(_now_ms()),
                    str(self._limit),
                    str(self._ttl_ms),
                )
                if int(result) == -2:
                    raise self._too_many(owner)
                return RunSlot(owner, token, "redis")
            except AgentApiError:
                raise
            except Exception as exc:  # noqa: BLE001 - 计数服务不可用时退化为进程内
                logger.warning("Agent 并发位 Redis 写入失败，退化为进程内计数: %s", exc)
        return await self._acquire_local(owner, token)

    async def renew(self, slot: RunSlot) -> None:
        if slot.backend == "redis" and self._redis is not None:
            try:
                await self._redis.eval(  # type: ignore[misc]
                    _RENEW_SCRIPT,
                    1,
                    _KEY_TEMPLATE.format(user=slot.user_id),
                    slot.token,
                    str(_now_ms()),
                    str(self._ttl_ms),
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("续期 Agent 并发位失败（等待 TTL 回收）: %s", exc)
        await self._renew_local(slot)

    async def release(self, slot: RunSlot) -> None:
        if slot.backend == "redis" and self._redis is not None:
            try:
                await self._redis.eval(  # type: ignore[misc]
                    _RELEASE_SCRIPT,
                    1,
                    _KEY_TEMPLATE.format(user=slot.user_id),
                    slot.token,
                )
                return
            except Exception as exc:  # noqa: BLE001 - 交给 TTL 回收
                logger.warning("释放 Agent 并发位失败（等待 TTL 回收）: %s", exc)
        await self._release_local(slot)

    # ---------------------------------------------------------------- 进程内兜底

    async def _acquire_local(self, owner: str, token: str) -> RunSlot:
        async with self._local_lock:
            now = _now_ms()
            held = {
                key: exp for key, exp in self._local.get(owner, {}).items() if exp > now
            }
            if len(held) >= self._limit:
                self._local[owner] = held
                raise self._too_many(owner)
            held[token] = now + self._ttl_ms
            self._local[owner] = held
        return RunSlot(owner, token, "local")

    async def _renew_local(self, slot: RunSlot) -> None:
        async with self._local_lock:
            held = self._local.get(slot.user_id)
            if held is None or slot.token not in held:
                return
            held[slot.token] = _now_ms() + self._ttl_ms

    async def _release_local(self, slot: RunSlot) -> None:
        async with self._local_lock:
            held = self._local.get(slot.user_id)
            if held is None:
                return
            held.pop(slot.token, None)
            if not held:
                self._local.pop(slot.user_id, None)

    def reset(self) -> None:
        """测试用：清空进程内计数。"""
        self._local.clear()

    def _too_many(self, owner: str) -> AgentApiError:
        logger.info("Agent 并发任务已达上限 user=%s, limit=%s", owner, self._limit)
        return AgentApiError(
            status.HTTP_429_TOO_MANY_REQUESTS,
            1200,
            f"同时进行的 Agent 任务已达上限（{self._limit} 个），请等待其中一个完成后再试",
        )


run_limiter = RunLimiter()
