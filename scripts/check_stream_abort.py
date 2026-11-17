"""Live check: abort an SSE stream mid-run and verify the run is closed out.

Credentials come from the environment so nothing secret lands in git:
  FREE_AGENT_BASE_URL      default http://127.0.0.1:8080
  FREE_AGENT_TEST_USER     required
  FREE_AGENT_TEST_PASSWORD required
"""

import asyncio
import json
import os
import sys

import httpx

BASE = os.getenv("FREE_AGENT_BASE_URL", "http://127.0.0.1:8080")
USER = os.getenv("FREE_AGENT_TEST_USER", "")
PASSWORD = os.getenv("FREE_AGENT_TEST_PASSWORD", "")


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

        created = await client.post(
            "/api/agent/conversations",
            json={"title": "abort-check", "pageId": os.getenv("FREE_AGENT_TEST_PAGE_ID")},
            headers=headers,
        )
        conv = created.json()["data"]["id"]
        print(f"CONV={conv}")

        body = {
            "goal": "生成一个营收总览页面，包含指标卡、趋势图和明细表",
            "conversationId": conv,
            "mode": "create",
        }

        run_id = ""
        frames = 0
        try:
            async with client.stream(
                "POST", "/api/agent/stream", json=body, headers=headers, timeout=10
            ) as response:
                async for line in response.aiter_lines():
                    frames += 1
                    if line.startswith("data:"):
                        payload = line[5:].strip()
                        print(f"FRAME {frames}: {payload[:120]}")
                        if not run_id:
                            match = json.loads(payload).get("data") or {}
                            run_id = match.get("runId") or ""
                    if run_id:
                        # Give the service a moment to persist the run before we cut
                        # the connection; a real client also spends longer before abort.
                        await asyncio.sleep(1.5)
                        break
        except httpx.HTTPError as exc:
            print(f"abort expected: {type(exc).__name__}")

        print(f"RUN={run_id}")
        await asyncio.sleep(3)

        detail = await client.get(f"/api/agent/runs/{run_id}", headers=headers)
        print(f"RUN_HTTP {detail.status_code} BODY {detail.text[:200]}")
        data = (detail.json() or {}).get("data") or {}
        print(f"AFTER_ABORT status={data.get('status')}")
        print(f"ABORT_ERROR_REPR={data.get('error')!r}")
        print(f"IS_DISCONNECT={data.get('error') == '客户端断开连接'}")

        conv_detail = await client.get(f"/api/agent/conversations/{conv}", headers=headers)
        payload = conv_detail.json()["data"]
        print(
            f"CONV_DETAIL last_run_status={payload.get('last_run_status')} "
            f"msgs={len(payload['messages'])}"
        )


asyncio.run(main())