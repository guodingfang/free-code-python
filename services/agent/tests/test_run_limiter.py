import pytest

from free_agent.agent.quota import RunLimiter


def _limiter(limit: int = 3) -> RunLimiter:
    limiter = RunLimiter()
    # 不传 redis_url：走进程内兜底，测试不依赖 Redis
    limiter.configure("", limit, 900)
    return limiter


async def test_allows_up_to_limit_then_rejects() -> None:
    limiter = _limiter(3)
    slots = [await limiter.acquire("u1") for _ in range(3)]
    assert len({slot.token for slot in slots}) == 3

    with pytest.raises(Exception) as excinfo:
        await limiter.acquire("u1")
    error = excinfo.value
    assert getattr(error, "status_code", None) == 429
    assert getattr(error, "code", None) == 1200
    assert "3" in getattr(error, "message", "")


async def test_release_frees_a_slot() -> None:
    limiter = _limiter(3)
    slots = [await limiter.acquire("u1") for _ in range(3)]
    await limiter.release(slots[0])

    # 释放一个之后可以再进一个
    extra = await limiter.acquire("u1")
    assert extra.token


async def test_release_is_idempotent() -> None:
    limiter = _limiter(3)
    slot = await limiter.acquire("u1")
    await limiter.release(slot)
    await limiter.release(slot)  # 重复释放不应报错，也不应释放别人的名额

    await limiter.acquire("u1")
    assert True


async def test_limit_is_per_user() -> None:
    limiter = _limiter(3)
    for _ in range(3):
        await limiter.acquire("u1")

    # 另一个用户不受影响
    other = await limiter.acquire("u2")
    assert other.user_id == "u2"


async def test_expired_slots_are_reclaimed() -> None:
    limiter = RunLimiter()
    limiter.configure("", 1, 1)  # TTL 1s
    first = await limiter.acquire("u1")

    # 模拟时间流逝：直接把过期时间拨到过去
    limiter._local["u1"][first.token] = 0

    slot = await limiter.acquire("u1")
    assert slot.token != first.token


async def test_renew_extends_ttl() -> None:
    limiter = _limiter(3)
    slot = await limiter.acquire("u1")
    before = limiter._local["u1"][slot.token]

    limiter._local["u1"][slot.token] = before - 600_000  # 手动缩短
    await limiter.renew(slot)

    assert limiter._local["u1"][slot.token] > before - 600_000
