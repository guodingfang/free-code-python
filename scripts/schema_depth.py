"""Measure nesting depth of generated PageSchemas.

"We sometimes get no hierarchy, everything is a sibling" is a shape problem, so
measure it: for each recent page_draft, report how many elements sit at each
depth and whether any container actually has children.
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections import Counter

BASE = os.getenv("FREE_AGENT_BASE_URL", "http://127.0.0.1:8080")
USER = os.getenv("FREE_AGENT_TEST_USER", "")
PASSWORD = os.getenv("FREE_AGENT_TEST_PASSWORD", "")


def post(path: str, body: dict, token: str | None = None, timeout: int = 60) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def get(path: str, token: str) -> dict:
    req = urllib.request.Request(
        BASE + path, headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def depth_profile(schema: dict) -> tuple[Counter, int, int]:
    """Return (elements per depth, max depth, number of containers with children)."""
    per_depth: Counter = Counter()
    max_depth = 0
    branching = 0

    def walk(items, depth: int) -> None:
        nonlocal max_depth, branching
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            per_depth[depth] += 1
            max_depth = max(max_depth, depth)
            kids = item.get("elements")
            if isinstance(kids, list) and kids:
                branching += 1
                walk(kids, depth + 1)

    walk(schema.get("elements"), 1)
    return per_depth, max_depth, branching


if not USER or not PASSWORD:
    raise SystemExit("set FREE_AGENT_TEST_USER / FREE_AGENT_TEST_PASSWORD first")

token = post("/api/auth/login", {"username": USER, "password": PASSWORD})["data"]["token"]
rows = post("/api/agent/runs/list", {"page": 1, "pageSize": 40}, token)["data"]["list"]
drafts = [
    r
    for r in rows
    if ((r.get("result") or {}).get("agent") or {}).get("kind") in ("page_draft", "page_modify")
]
print(f"page runs: {len(drafts)}")
print(f"{'goal':26} {'depth':6} {'branch':6} {'per-depth':22} map?")
print("-" * 84)
for row in drafts[:12]:
    detail = get("/api/agent/runs/" + row["id"], token)["data"]
    agent = (detail.get("result") or {}).get("agent") or {}
    schema = (agent.get("artifacts") or {}).get("schema") or {}
    per_depth, max_depth, branching = depth_profile(schema)
    has_map = bool(schema.get("elementsMap"))
    label = "".join(f"{d}:{n} " for d, n in sorted(per_depth.items()))
    print(
        f"{(detail.get('goal') or '')[:24]:26} {max_depth:<6} {branching:<6} {label:22} {has_map}"
    )
