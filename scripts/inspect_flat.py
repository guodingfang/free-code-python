"""Dump the internals of the flat (depth=1) generated schema to find what is missing."""

from __future__ import annotations

import json
import urllib.request
from collections import Counter

BASE = "http://127.0.0.1:8080"


def post(path: str, body: dict, token: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def get(path: str, token: str) -> dict:
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def max_depth(schema: dict) -> int:
    best = 0

    def walk(items, depth):
        nonlocal best
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            best = max(best, depth)
            walk(item.get("elements"), depth + 1)

    walk(schema.get("elements"), 1)
    return best


token = post("/api/auth/login", {"username": "admin", "password": "admin123"})["data"]["token"]
rows = post("/api/agent/runs/list", {"page": 1, "pageSize": 40}, token)["data"]["list"]

flat_id = None
for row in rows:
    kind = ((row.get("result") or {}).get("agent") or {}).get("kind")
    if kind not in ("page_draft", "page_modify"):
        continue
    detail = get("/api/agent/runs/" + row["id"], token)["data"]
    schema = ((detail.get("result") or {}).get("agent") or {}).get("artifacts", {}).get("schema") or {}
    if max_depth(schema) == 1 and len(schema.get("elements") or []) > 5:
        flat_id = row["id"]
        break

if not flat_id:
    raise SystemExit("no flat schema found")

detail = get("/api/agent/runs/" + flat_id, token)["data"]
schema = ((detail.get("result") or {}).get("agent") or {}).get("artifacts", {}).get("schema") or {}
elements = schema.get("elements") or []
emap = schema.get("elementsMap") or {}

print("run      :", flat_id)
print("runId err:", detail.get("error"))
print("elements :", len(elements))
print("map size :", len(emap))
print("types    :", dict(Counter(e.get("type") for e in elements if isinstance(e, dict))))
print()
print("first 6 elements: id / type / has children / parent hints")
for element in elements[:6]:
    if not isinstance(element, dict):
        continue
    extra = {
        k: element[k]
        for k in ("parentId", "parent", "children", "childTypes", "slot")
        if k in element
    }
    print(
        "  %-22s %-14s kids=%-5s %s"
        % (
            element.get("id"),
            element.get("type"),
            len(element.get("elements") or []),
            extra or "-",
        )
    )

print()
print("elementsMap sample (first 4):")
for key, value in list(emap.items())[:4]:
    if isinstance(value, dict):
        print(
            "  %-22s type=%-14s kids=%-5s parentId=%r"
            % (key, value.get("type"), len(value.get("elements") or []), value.get("parentId"))
        )
