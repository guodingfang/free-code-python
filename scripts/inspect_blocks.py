"""Inspect top-level block labels of the most recent page_draft run."""

from __future__ import annotations

import json
import urllib.request

BASE = "http://127.0.0.1:8080"

login = urllib.request.Request(
    BASE + "/api/auth/login",
    data=json.dumps({"username": "admin", "password": "admin123"}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
token = json.loads(urllib.request.urlopen(login, timeout=30).read())["data"]["token"]
headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

req = urllib.request.Request(
    BASE + "/api/agent/runs/list",
    data=json.dumps({"page": 1, "pageSize": 20}).encode(),
    headers=headers,
    method="POST",
)
rows = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]["list"]
target = next(
    (
        r
        for r in rows
        if ((r.get("result") or {}).get("agent") or {}).get("kind") == "page_draft"
    ),
    None,
)
if target is None:
    raise SystemExit("no page_draft run found")

detail = json.loads(
    urllib.request.urlopen(
        urllib.request.Request(BASE + "/api/agent/runs/" + target["id"], headers=headers),
        timeout=30,
    ).read()
)["data"]
agent = (detail.get("result") or {}).get("agent") or {}
summary = agent.get("summary") or {}
print("goal      :", detail.get("goal"))
print("blockNames:", summary.get("blockNames"))

schema = (agent.get("artifacts") or {}).get("schema") or {}
elements = schema.get("elements") or []
root = elements[0] if elements else None
children = root.get("elements") if isinstance(root, dict) else None
print("top-level children:", len(children or []))
for child in (children or [])[:6]:
    if not isinstance(child, dict):
        continue
    print(
        "  id=%s type=%s name=%r title=%r"
        % (
            child.get("id"),
            child.get("type"),
            child.get("name"),
            ((child.get("config") or {}).get("props") or {}).get("title"),
        )
    )
