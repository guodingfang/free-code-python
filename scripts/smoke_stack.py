"""Smoke-test the live stack: login via gateway, then one short Agent run."""

from __future__ import annotations

import json
import os
import sys
import urllib.request

BASE = os.getenv("FREE_AGENT_BASE_URL", "http://127.0.0.1:8080")
USER = os.getenv("FREE_AGENT_TEST_USER", "")
PASSWORD = os.getenv("FREE_AGENT_TEST_PASSWORD", "")
GOAL = sys.argv[1] if len(sys.argv) > 1 else "系统里有哪些组件"


def post(path: str, body: dict, token: str | None = None, timeout: int = 60) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def stream(body: dict, token: str, timeout: int = 600) -> list[tuple[str, dict]]:
    req = urllib.request.Request(
        BASE + "/api/agent/stream",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    out: list[tuple[str, dict]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        name = None
        data: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if name:
            try:
                out.append((name, json.loads("\n".join(data)) if data else {}))
            except json.JSONDecodeError:
                pass
    return out


if not USER or not PASSWORD:
    raise SystemExit("set FREE_AGENT_TEST_USER / FREE_AGENT_TEST_PASSWORD first")

token = post("/api/auth/login", {"username": USER, "password": PASSWORD})["data"]["token"]
print("login: ok")

events = stream({"goal": GOAL}, token)
run: dict = {}
message = ""
tools: list[str] = []
for name, payload in events:
    if name == "step.completed":
        step = payload.get("data") or {}
        tools.append(f"{step.get('tool')}:{step.get('status')}")
    if name in ("run.completed", "run.failed"):
        run = payload.get("data") or {}
        message = str(payload.get("message") or "")

agent = (run.get("result") or {}).get("agent") or {}
print("goal     :", GOAL)
print("status   :", run.get("status"))
print("kind     :", agent.get("kind"))
print("steps    :", tools)
print("answer   :", (run.get("answer") or message or "")[:100])
print("error    :", (run.get("error") or "")[:120])
