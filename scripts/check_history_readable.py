"""Live check: conversation history should describe each turn without extra GETs.

Credentials come from the environment so nothing secret lands in git:
  FREE_AGENT_BASE_URL      default http://127.0.0.1:8080
  FREE_AGENT_TEST_USER     required
  FREE_AGENT_TEST_PASSWORD required
"""

import asyncio
import json
import os

import httpx

BASE = os.getenv("FREE_AGENT_BASE_URL", "http://127.0.0.1:8080")
USER = os.getenv("FREE_AGENT_TEST_USER", "")
PASSWORD = os.getenv("FREE_AGENT_TEST_PASSWORD", "")


async def main() -> None:
    if not USER or not PASSWORD:
        print("set FREE_AGENT_TEST_USER / FREE_AGENT_TEST_PASSWORD first")
        raise SystemExit(2)

    async with httpx.AsyncClient(base_url=BASE, timeout=240) as client:
        login = await client.post(
            "/api/auth/login", json={"username": USER, "password": PASSWORD}
        )
        headers = {"Authorization": f"Bearer {login.json()['data']['token']}"}

        created = await client.post(
            "/api/agent/conversations", json={"title": "history-check"}, headers=headers
        )
        conv = created.json()["data"]["id"]
        print(f"CONV={conv}")

        body = {
            "goal": "新建一个营收总览页面，包含筛选区、指标卡、趋势图和明细表",
            "conversationId": conv,
            "mode": "create",
        }
        async with client.stream(
            "POST", "/api/agent/stream", json=body, headers=headers
        ) as response:
            async for _line in response.aiter_lines():
                pass

        detail = await client.get(f"/api/agent/conversations/{conv}", headers=headers)
        payload = detail.json()["data"]
        print(f"LAST_RUN_STATUS={payload.get('last_run_status')}")
        for message in payload["messages"]:
            print(
                json.dumps(
                    {
                        "role": message["role"],
                        "run_id": message.get("run_id"),
                        "kind": message.get("kind"),
                        "run_status": message.get("run_status"),
                        "summary_keys": sorted((message.get("summary") or {}).keys()),
                        "content": message["content"],
                    },
                    ensure_ascii=False,
                )
            )


asyncio.run(main())
