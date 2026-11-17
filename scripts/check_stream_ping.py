"""Live check: confirm the SSE stream emits periodic ping frames during a long step.

Credentials come from the environment so nothing secret lands in git:
  FREE_AGENT_BASE_URL      default http://127.0.0.1:8080
  FREE_AGENT_TEST_USER     required
  FREE_AGENT_TEST_PASSWORD required
"""

import asyncio
import os
from collections import Counter
from itertools import pairwise

import httpx

BASE = os.getenv("FREE_AGENT_BASE_URL", "http://127.0.0.1:8080")
USER = os.getenv("FREE_AGENT_TEST_USER", "")
PASSWORD = os.getenv("FREE_AGENT_TEST_PASSWORD", "")
WATCH_SECONDS = 40


async def main() -> None:
    if not USER or not PASSWORD:
        print("set FREE_AGENT_TEST_USER / FREE_AGENT_TEST_PASSWORD first")
        raise SystemExit(2)

    async with httpx.AsyncClient(base_url=BASE, timeout=30) as client:
        login = await client.post(
            "/api/auth/login", json={"username": USER, "password": PASSWORD}
        )
        token = login.json()["data"]["token"]
        headers = {"Authorization": f"Bearer {token}"}

        body = {
            "goal": "生成一个营收总览页面，包含指标卡、趋势图和明细表",
            "pageId": os.getenv("FREE_AGENT_TEST_PAGE_ID"),
            "mode": "create",
        }

        events: Counter[str] = Counter()
        pings: list[float] = []
        started = asyncio.get_event_loop().time()

        try:
            async with client.stream(
                "POST", "/api/agent/stream", json=body, headers=headers, timeout=200
            ) as response:
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        current = line[6:].strip()
                        events[current] += 1
                        if current == "ping":
                            pings.append(round(asyncio.get_event_loop().time() - started, 1))
                    if asyncio.get_event_loop().time() - started > WATCH_SECONDS:
                        break
        except httpx.HTTPError as exc:
            print(f"stream closed: {type(exc).__name__}")

        print(f"EVENTS={dict(events)}")
        print(f"PING_TIMES={pings}")
        print(f"PING_OK={len(pings) >= 2}")
        if len(pings) > 1:
            print(f"PING_GAPS={[round(b - a, 1) for a, b in pairwise(pings)]}")


asyncio.run(main())
