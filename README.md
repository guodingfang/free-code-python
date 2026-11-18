# free-agent

FreeCode Agent orchestration service.

## Boundaries

```text
Python: Agent loop, tool selection, run state, SSE
Java:   business capabilities, permissions, ACL, writes, audit
```

Python **must not** connect to business MySQL/MongoDB/Redis. All business access goes through
Java tool APIs and forwards the caller's authorization.

## Layout

```text
app/
├── main.py            FastAPI 入口（校验错误 → 1001 信封；AgentApiError → 对应 HTTP/code）
├── config.py          env 驱动配置（FREE_AGENT_ 前缀）
├── mcp_server.py      只读 MCP Server（stdio / sse）
├── agent/
│   ├── graph.py       有界 ReAct 图：守卫 → 显式 mode → LLM 决策 → 降级兜底
│   ├── service.py     编排：run / stream / approve / publish，result.agent 契约
│   ├── models.py      Run / Step / Message / 请求 DTO
│   ├── registry.py    运行中任务的注册与取消
│   ├── quota.py       单用户并发位（Redis ZSET，未配置 Redis 时退化为进程内）
│   ├── store.py       Run 持久化（Redis）
│   ├── conversation_store.py  会话与消息（Redis）
│   ├── schema.py      dotted-key 归一、区块名提取
│   └── diff.py        PageSchema 差异
├── api/
│   ├── runs.py        /api/agent/** 路由与 SSE
│   ├── health.py      /health
│   └── envelope.py    统一响应与 AgentApiError
└── clients/
    ├── java.py        调 Java 工具 API（转发调用方 Authorization）
    └── llm.py         LLM 路由决策（可选，未配置则退化为兜底）
```

## Scripts

全部读环境变量，不写死凭据（见下方 Environment）：

| 脚本 | 用途 |
|---|---|
| `smoke_stack.py` | 全栈冒烟：登录 → 一条短跑，验证网关到 Agent 的链路 |
| `probe_stream.py` | 只探测 SSE 流：打到哪里、多少字节、出现哪些事件，用于判断是超时还是解析问题 |
| `schema_depth.py` | 统计历史页面的层级深度，用于发现「一切扁平」的退化 |
| `check_stream_ping.py` | 验证 SSE 心跳间隔 |
| `check_stream_abort.py` | 验证客户端断开后 run 收敛为 `cancelled` |
| `check_history_readable.py` | 验证会话历史的消息结构与可读摘要 |
| `compare_agent_vs_legacy.py` | Agent 与原 AI 的对比评测，产出 Markdown + JSON |
| `migrate_summary_field.py` | 一次性数据迁移（`elementCount` → `topLevelElementCount`），幂等 |
| `run-agent.ps1` | 守护进程：崩溃后自动重启（`-NoRestart` 单次运行） |

已有评测结果：`compare-report-2.md` / `.json`（改造后的 10 条用例对比）。

## Run

```bash
py -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

Then pick one entry point. All of them use `FREE_AGENT_APP_PORT` from `.env` (default `8085`),
so the port is configured in exactly one place:

```bash
free-agent            # console script, same entry point the Docker image uses
python -m app.main    # equivalent
```

For day-to-day development use the uvicorn CLI, which owns the port itself and adds hot reload:

```bash
uvicorn app.main:app --reload --port 8085
```

`FREE_AGENT_APP_PORT` is **not** read on that last path: uvicorn's CLI decides the port, so pass
`--port` (or set `UVICORN_PORT`) explicitly and keep it equal to `.env`.

Health:

```text
GET http://127.0.0.1:8085/health
```

## Environment

```text
FREE_AGENT_APP_PORT=8085
FREE_AGENT_JAVA_BASE_URL=http://free-gateway:8080
FREE_AGENT_JAVA_TIMEOUT_SECONDS=30
FREE_AGENT_REDIS_URL=redis://127.0.0.1:6379/0
FREE_AGENT_MAX_CONCURRENT_RUNS_PER_USER=3
FREE_AGENT_RUN_LOCK_TTL_SECONDS=900
```

Do not commit tokens or credentials.

## Concurrency

单用户同时最多 **3** 个 Agent 任务（`FREE_AGENT_MAX_CONCURRENT_RUNS_PER_USER`）：

- 闸门在进入 Agent 循环**之前**：超限直接返回 `429` + `{"code":1200,"message":"同时进行的 Agent 任务已达上限（3 个）…"}`，
  不会留下一条注定失败的 run 记录。
- 状态放 Redis ZSET `free-agent:lock:run:{userId}`（member=run token，score=过期时间戳），
  多副本共享；未配置 `FREE_AGENT_REDIS_URL` 时退化为进程内计数，并在启动日志告警。
- 每个 run 推进一步就续期一次；进程崩溃后由 TTL（默认 900s）自动回收名额。
- 该值必须与 free-code 的 `ai.limits.max-streams-per-user` 保持一致：一个 run 会占用
  free-ai 的一个生成流，那边超限同样会失败。


## Identity

The service trusts `X-User-Id`, injected by `free-gateway` after it verifies the JWT and
strips any client-supplied identity headers. This mirrors the Java services, so the
deployment boundary (no published port) is what protects it.

Decoding the JWT subject inside the agent is **off by default**; enable it only when
debugging directly against 8085:

```text
FREE_AGENT_ALLOW_DECODED_JWT_FALLBACK=true
```

Scripts under `scripts/` expect credentials from the environment:

```text
FREE_AGENT_BASE_URL       default http://127.0.0.1:8080
FREE_AGENT_TEST_USER
FREE_AGENT_TEST_PASSWORD
FREE_AGENT_TEST_PAGE_ID   optional
```

Never commit a username/password pair.

## Deployment

The service is internal-only. It should be reached through `free-gateway` at `/api/agent/**`
and must not publish a host port in production.

## MCP Server

只暴露只读工具：

```text
search_knowledge
get_page
list_components
list_metrics
```

启动：

```bash
$env:FREE_AGENT_MCP_TOKEN="<user-jwt>"
$env:FREE_AGENT_MCP_TRANSPORT="stdio"   # 或 sse
python -m app.mcp_server
```

SSE 模式：

```text
FREE_AGENT_MCP_HOST=127.0.0.1
FREE_AGENT_MCP_PORT=8090
FREE_AGENT_MCP_TRANSPORT=sse
```

MCP Server 仍然通过 Java 工具 API 访问业务能力，不直连数据库；写页面不通过 MCP 暴露。

## 一次性数据迁移

`summary.elementCount` 已改名为 `topLevelElementCount`，历史 Run 与消息已迁移：

```powershell
python scripts/migrate_summary_field.py           # dry run
python scripts/migrate_summary_field.py --apply   # 执行
```

脚本幂等、保持 TTL，只改 Agent 状态，不触碰业务数据。

