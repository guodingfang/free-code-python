"""Hit the Agent SSE endpoint directly (bypassing the gateway) and report where it stops."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8085/api/agent/stream"
GOAL = sys.argv[2] if len(sys.argv) > 2 else "新建一个营收总览页面，包含指标卡和趋势图"

login = urllib.request.Request(
    "http://127.0.0.1:8080/api/auth/login",
    data=json.dumps({"username": os.getenv("FREE_AGENT_TEST_USER", ""), "password": os.getenv("FREE_AGENT_TEST_PASSWORD", "")}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
token = json.loads(urllib.request.urlopen(login, timeout=30).read())["data"]["token"]

req = urllib.request.Request(
    URL,
    data=json.dumps({"goal": GOAL}).encode(),
    headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        # The agent trusts the gateway-injected identity header.
        "X-User-Id": "1",
        "X-Username": "admin",
    },
    method="POST",
)

started = time.perf_counter()
chunks: list[bytes] = []
try:
    with urllib.request.urlopen(req, timeout=600) as resp:
        while True:
            block = resp.read(4096)
            if not block:
                break
            chunks.append(block)
except urllib.error.HTTPError as exc:
    print("HTTP", exc.code, exc.read().decode("utf-8", "replace")[:300])
except Exception as exc:  # noqa: BLE001 - truncation is the thing under test
    print(f"{type(exc).__name__} after {round(time.perf_counter() - started, 1)}s: {exc}")

raw = b"".join(chunks).decode("utf-8", "replace")
print("url      :", URL)
print("goal     :", GOAL)
print("elapsed  :", round(time.perf_counter() - started, 1), "s")
print("bytes    :", len(raw))
print("events   :", [ln[6:].strip() for ln in raw.splitlines() if ln.startswith("event:")])
print("tail     :", raw[-300:].replace("\n", " | "))
