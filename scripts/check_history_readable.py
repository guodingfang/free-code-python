"""Live check: conversation history should describe each turn without extra GETs."""

import asyncio
import json

import httpx

BASE = "http://192.168.9.147:8080"


async def main() -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=240) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin123"},
        )
        headers = {"Authorization": f"Bearer {login.json()['data']['token']}"}

        created = await client.post(
            "/api/agent/conversations",
            json={"title": "历史可读性"},
            headers=headers,
        )
        conv = created.json()["data"]["id"]
        print(f"CONV={conv}")

        for goal, mode in [
            ("新建一个营收总览页面，包含筛选区、指标卡、趋势图和明细表", "create"),
        ]:
            body = {"goal": goal, "conversationId": conv, "mode": mode}
            async with client.stream(
                "POST", "/api/agent/stream", json=body, headers=headers
            ) as response:
                async for line in response.aiter_lines():
                    if line.startswith("event: run.completed") or line.startswith(
                        "event: run.failed"
                    ):
                        pass

        detail = await client.get(f"/api/agent/conversations/{conv}", headers=headers)
        payload = detail.json()["data"]
        print(f"LAST_RUN_STATUS={payload.get('last_run_status')}")
        for message in payload["messages"]:
            summary = message.get("summary") or {}
            print(
                json.dumps(
                    {
                        "role": message["role"],
                        "run_id": message.get("run_id"),
                        "kind": message.get("kind"),
                        "run_status": message.get("run_status"),
                        "summary_keys": sorted(summary.keys()),
                        "content": message["content"],
                    },
                    ensure_ascii=False,
                )
            )


asyncio.run(main())
