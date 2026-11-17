"""Side-by-side comparison: Agent (/api/agent) vs legacy AI (/api/ai/chat/stream).

Purpose: quantify the claim "the legacy assistant is inaccurate and cannot do
multi-turn edits". Runs the same goals through both paths, records objective
signals (schema produced, validation, latency, citations, structure), and writes a
Markdown report.

The script is self-contained and idempotent:

  - creates a scratch page with a minimal schema for the edit cases
  - deletes that page at the end (also on failure)

Credentials come from the environment, never from the repo:

  FREE_AGENT_BASE_URL           default http://127.0.0.1:8080
  FREE_AGENT_TEST_USER
  FREE_AGENT_TEST_PASSWORD

Usage:
  python scripts/compare_agent_vs_legacy.py            # full run
  python scripts/compare_agent_vs_legacy.py --limit 4  # smoke run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

BASE = os.getenv("FREE_AGENT_BASE_URL", "http://127.0.0.1:8080")
USER = os.getenv("FREE_AGENT_TEST_USER", "")
PASSWORD = os.getenv("FREE_AGENT_TEST_PASSWORD", "")

AGENT_TIMEOUT = 300
LEGACY_TIMEOUT = 300


@dataclass
class Case:
    key: str
    goal: str
    kind: str  # create | modify | query


CASES: list[Case] = [
    Case("c1", "新建一个营收总览页面，包含指标卡、趋势图和明细表", "create"),
    Case("c2", "帮我做一个营收总览页面，能按月份筛选", "create"),
    Case("c3", "生成营收总览页，要有持仓电量和持仓电费", "create"),
    Case("c4", "营收总览开发", "create"),
    Case("c5", "我想看营收情况", "create"),
    Case("m1", "把页面标题改大一点", "modify"),
    Case("m2", "在页面里增加一个趋势图区块", "modify"),
    Case("m3", "把标题文字改成「营收总览」", "modify"),
    Case("q1", "营收总览的指标口径是什么", "query"),
    Case("q2", "系统里有哪些组件", "query"),
]


@dataclass
class Result:
    case: str
    system: str
    ok: bool = False
    duration_s: float = 0.0
    status: str = ""
    has_schema: bool = False
    block_count: int = 0
    validated: object = None
    error_count: int = 0
    warning_count: int = 0
    citation_count: int = 0
    kind: str = ""
    error: str = ""
    detail: dict = field(default_factory=dict)


def http_json(method: str, path: str, token: str, body: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def login() -> str:
    data = json.dumps({"username": USER, "password": PASSWORD}).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/api/auth/login",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))["data"]["token"]


class Token:
    """Access tokens live 15 minutes; a full comparison run takes longer.

    Refresh proactively well before expiry, and treat an unparsable body that
    carries ``1002`` as an expiry so a single case cannot poison the rest of
    the run.
    """

    REFRESH_AFTER_SECONDS = 12 * 60

    def __init__(self) -> None:
        self.value = login()
        self.issued_at = time.monotonic()

    def refresh(self) -> str:
        self.value = login()
        self.issued_at = time.monotonic()
        return self.value

    def ensure_fresh(self) -> str:
        if time.monotonic() - self.issued_at > self.REFRESH_AFTER_SECONDS:
            self.refresh()
        return self.value

    def is_expired_error(self, message: str) -> bool:
        return "1002" in message or "token" in message.lower() or "401" in message


def base_schema(name: str) -> dict:
    title = {
        "id": "el_title",
        "type": "Title",
        "name": "标题",
        "config": {"props": {"text": name, "level": 1}},
        "elements": [],
    }
    return {
        "pageName": name,
        "elements": [
            {
                "id": "el_page",
                "type": "PageContainer",
                "name": "页面容器",
                "config": {"props": {"showHeader": False}},
                "elements": [title],
            }
        ],
        "elementsMap": {"el_title": title},
        "apis": {},
        "dicts": [],
        "variables": [],
        "events": [],
        "config": {},
    }


def create_scratch_page(token: str) -> tuple[str, dict]:
    name = f"Agent对比测试页-{int(time.time())}"
    created = http_json("POST", "/api/pages/create", token, {"name": name})
    page_id = created["data"]["id"]
    schema = base_schema(name)
    http_json("POST", "/api/pages/update", token, {"id": page_id, "schema": schema})
    detail = http_json("GET", f"/api/pages/detail?id={page_id}", token)
    return page_id, detail["data"]


def delete_page(token: str, page_id: str) -> None:
    try:
        http_json("POST", "/api/pages/delete", token, {"id": page_id})
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask results
        print(f"cleanup failed for {page_id}: {exc}", file=sys.stderr)


def sse_events(raw: str):
    """Yield (event, payload) pairs.

    Two upstreams disagree on details that matter to a naive parser:
      - free-ai writes ``event:done`` (no space); sse-starlette writes ``event: done``
      - sse-starlette separates frames with CRLF, free-ai with LF
    Normalising both keeps a 236s run from looking like "0 events".
    """
    for block in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        if not block.strip():
            continue
        name = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if name is None:
            continue
        payload = "\n".join(data_lines)
        try:
            yield name, json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            continue


def sse_result(token: str, body: dict, timeout: int) -> dict:
    """Consume an SSE stream and return the last `done` payload (legacy AI)."""
    req = urllib.request.Request(
        BASE + "/api/ai/chat/stream",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")

    done: dict | None = None
    error: dict | None = None
    for name, payload in sse_events(raw):
        if name == "done":
            done = payload
        elif name == "error":
            error = payload
    if done is not None:
        return done
    if error is not None:
        raise RuntimeError(f"upstream error: {error.get('message') or error}")
    raise RuntimeError(
        f"legacy stream produced no done event ({len(raw)} bytes): {raw[:160]}"
    )


def sse_post(path: str, token: str, body: dict, timeout: int) -> tuple[list[tuple[str, dict]], str]:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return list(sse_events(raw)), raw


def measure_agent(
    tokens: Token, case: Case, page_id: str | None, page_schema: dict | None
) -> Result:
    """Drive the documented main path: SSE, not the sync endpoint.

    The sync ``/runs`` call is capped by the gateway's 240s response timeout,
    while a full generate run can take longer — measuring through it reports
    gateway limits as product failures.
    """
    result = Result(case=case.key, system="agent")
    body: dict = {"goal": case.goal, "mode": "auto"}
    if page_id:
        body["pageId"] = page_id
    if page_schema:
        body["pageSchema"] = page_schema

    for attempt in (1, 2):
        started = time.perf_counter()
        try:
            events, raw = sse_post("/api/agent/stream", tokens.ensure_fresh(), body, AGENT_TIMEOUT)
            result.duration_s = round(time.perf_counter() - started, 1)
            run: dict = {}
            message = ""
            for name, payload in events:
                data = payload.get("data") if isinstance(payload, dict) else None
                if name in ("run.completed", "run.failed") and isinstance(data, dict):
                    run = data
                    message = str(payload.get("message") or "")
            if not run:
                raise RuntimeError(f"no terminal event ({len(events)} events): {raw[:160]}")
            result.status = run.get("status") or ""
            agent = (run.get("result") or {}).get("agent") or {}
            result.kind = agent.get("kind") or ""
            summary = agent.get("summary") or {}
            artifacts = agent.get("artifacts") or {}
            schema = artifacts.get("schema") or {}
            result.has_schema = bool(schema.get("elements"))
            result.block_count = count_elements(schema)
            result.validated = summary.get("validated")
            result.error_count = int(summary.get("errorCount") or 0)
            result.warning_count = int(summary.get("warningCount") or 0)
            cit = artifacts.get("citations") or (run.get("result") or {}).get("citations") or []
            result.citation_count = len(cit) if isinstance(cit, list) else 0
            result.error = (run.get("error") or message or "")[:200]
            result.ok = result.status == "succeeded"
            result.detail = {
                "steps": [s.get("tool") for s in (run.get("steps") or [])],
                "answer": (run.get("answer") or "")[:120],
            }
            return result
        except Exception as exc:  # noqa: BLE001 - a failed call is data, not a crash
            result.duration_s = round(time.perf_counter() - started, 1)
            text = f"{type(exc).__name__}: {exc}"
            result.error = text
            if attempt == 1 and tokens.is_expired_error(text):
                tokens.refresh()
                continue
            return result
    return result


def measure_legacy(
    tokens: Token, case: Case, page_schema: dict | None, page_id: str | None
) -> Result:
    result = Result(case=case.key, system="legacy")
    if case.kind == "query":
        result.error = "legacy assistant has no tool/query capability"
        return result

    scene = "page_modify" if case.kind == "modify" else "page_generate"
    body: dict = {
        "scene": scene,
        "message": case.goal,
        "context": {"pageSchema": page_schema or base_schema("空页面")},
    }
    if page_id:
        body["pageId"] = page_id
    for attempt in (1, 2):
        started = time.perf_counter()
        try:
            done = sse_result(tokens.ensure_fresh(), body, LEGACY_TIMEOUT)
            result.duration_s = round(time.perf_counter() - started, 1)
            payload = done.get("result") or {}
            schema = payload.get("schema") or {}
            result.has_schema = bool(schema.get("elements"))
            result.validated = payload.get("validated")
            validation = payload.get("validation") or {}
            result.error_count = len(validation.get("errors") or [])
            result.warning_count = len(validation.get("warnings") or [])
            result.block_count = count_elements(schema)
            result.status = "succeeded" if result.has_schema else "empty"
            result.ok = result.has_schema
            result.kind = scene
            result.detail = {"truncated": payload.get("truncated")}
            return result
        except Exception as exc:  # noqa: BLE001
            result.duration_s = round(time.perf_counter() - started, 1)
            text = f"{type(exc).__name__}: {exc}"
            result.error = text
            if attempt == 1 and tokens.is_expired_error(text):
                tokens.refresh()
                continue
            return result
    return result


def count_elements(schema: dict) -> int:
    """Count real components, excluding the PageContainer wrapper.

    The two systems emit different shapes for the same page:
      - Agent keeps a nested tree (PageContainer > blocks > children)
      - legacy AI emits a flat ``elements`` list plus ``elementsMap``
    Counting every distinct non-container element makes the two comparable
    regardless of nesting.
    """
    seen: dict[str, dict] = {}

    def walk(items) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            identifier = item.get("id")
            if isinstance(identifier, str):
                if identifier in seen:
                    continue
                seen[identifier] = item
            walk(item.get("elements"))

    walk(schema.get("elements"))
    for identifier, item in (schema.get("elementsMap") or {}).items():
        if isinstance(item, dict) and identifier not in seen:
            seen[str(identifier)] = item

    return sum(1 for item in seen.values() if item.get("type") != "PageContainer")


def report(results: list[Result], cases: list[Case], out: Path) -> str:
    by_key: dict[str, dict[str, Result]] = {}
    for row in results:
        by_key.setdefault(row.case, {})[row.system] = row

    lines = ["# Agent vs 原 AI 对比报告", "", f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
    lines.append("## 总览")
    lines.append("")
    lines.append("| 系统 | 用例 | 可用产出 | 平均耗时 | 校验错误合计 |")
    lines.append("|---|---|---|---|---|")
    for system in ("agent", "legacy"):
        rows = [r for r in results if r.system == system and r.status != "skipped"]
        usable = sum(1 for r in rows if r.ok and r.has_schema)
        durations = [r.duration_s for r in rows if r.duration_s]
        avg = round(sum(durations) / len(durations), 1) if durations else 0
        errs = sum(r.error_count for r in rows)
        lines.append(f"| {system} | {len(rows)} | {usable} | {avg}s | {errs} |")

    lines.extend(["", "## 逐条明细", ""])
    lines.append("| 用例 | 类型 | 目标 | Agent | 耗时 | 元素 | 校验 | 步骤 | 原AI | 耗时 | 元素 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for case in cases:
        pair = by_key.get(case.key, {})
        a = pair.get("agent")
        l = pair.get("legacy")
        steps = ",".join(a.detail.get("steps") or []) if a and a.detail else "-"
        lines.append(
            "| {k} | {kind} | {goal} | {as_} | {ad} | {ab} | {av} | {st} | {ls} | {ld} | {lb} |".format(
                k=case.key,
                kind=case.kind,
                goal=case.goal[:26],
                as_=status_label(a),
                ad=f"{a.duration_s}s" if a else "-",
                ab=a.block_count if a else "-",
                av=(a.validated if a else "-"),
                st=steps,
                ls=status_label(l),
                ld=f"{l.duration_s}s" if l else "-",
                lb=l.block_count if l else "-",
            )
        )

    lines.extend(["", "## 失败与异常", ""])
    any_failure = False
    for row in results:
        if row.error:
            any_failure = True
            lines.append(f"- **{row.case} / {row.system}**：{row.error}")
    if not any_failure:
        lines.append("无")

    text = "\n".join(lines) + "\n"
    out.write_text(text, encoding="utf-8")
    out.with_suffix(".json").write_text(
        json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return text


def status_label(row: Result | None) -> str:
    if row is None:
        return "-"
    if row.error and not row.status:
        return "ERR"
    if not row.has_schema and row.status in ("", "empty"):
        return "空"
    return f"{row.status}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="only run the first N cases")
    parser.add_argument("--out", default="compare-report.md")
    args = parser.parse_args()

    if not USER or not PASSWORD:
        print("set FREE_AGENT_TEST_USER / FREE_AGENT_TEST_PASSWORD first")
        raise SystemExit(2)

    cases = CASES[: args.limit] if args.limit else CASES
    tokens = Token()
    page_id, page_detail = create_scratch_page(tokens.ensure_fresh())
    print(f"scratch page: {page_id}")

    results: list[Result] = []
    try:
        for case in cases:
            schema = page_detail if case.kind == "modify" else None
            pid = page_id if case.kind == "modify" else None
            print(f"[{case.key}] agent  ... ", end="", flush=True)
            a = measure_agent(tokens, case, pid, schema)
            print(f"{status_label(a)} {a.duration_s}s blocks={a.block_count}")
            results.append(a)

            print(f"[{case.key}] legacy ... ", end="", flush=True)
            l = measure_legacy(tokens, case, schema, pid)
            print(f"{status_label(l)} {l.duration_s}s blocks={l.block_count}")
            results.append(l)
    finally:
        delete_page(tokens.ensure_fresh(), page_id)

    out = Path(args.out)
    text = report(results, cases, out)
    print()
    print(text)
    print(f"report -> {out}")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 - older consoles may not support it
        print("stdout is not utf-8; report may render Chinese poorly", file=sys.stderr)
    main()
