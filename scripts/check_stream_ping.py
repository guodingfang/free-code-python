"""Live check: confirm the SSE stream emits periodic ping frames during a long step."""

import asyncio
import json
from collections import Counter

import httpx

BASE = "http://192.168.9.147:8080"
WATCH_SECONDS = 40


async def main() -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin123"},
        )
        token = login.json()["data"]["token"]
        headers = {"Authorization": f"Bearer {token}"}

        body = {
            "goal": "生成一个营收总览页面，包含指标卡、趋势图和明细表",
            "pageId": "2116091024491933698",
            "mode": "create",
        }

        events: Counter[str] = Counter()
        pings: list[float] = []
        started = asyncio.get_event_loop().time()

        try:
            async with client.stream(
                "POST", "/api/agent/stream", json=body, headers=headers, timeout=200
            ) as response:
                current = ""
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        current = line[6:].strip()
                        events[current] += 1
                        if current == "ping":
                            elapsed = asyncio.get_event_loop().time() - started
                            pings.append(round(elapsed, 1))
                    if asyncio.get_event_loop().time() - started > WATCH_SECONDS:
                        break
        except httpx.HTTPError as exc:
            print(f"stream closed: {type(exc).__name__}")

        print(f"EVENTS={dict(events)}")
        print(f"PING_TIMES={pings}")
        print(f"PING_OK={len(pings) >= 2}")
        if pings:
            gaps = [round(b - a, 1) for a, b in zip(pings, pings[1:])]
            print(f"PING_GAPS={gaps}")


asyncio.run(main())
