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
├── main.py          FastAPI entrypoint
├── config.py        env-driven settings
└── api/health.py    liveness
```

Planned:

```text
app/graph/           LangGraph state machines
app/tools/           thin adapters to Java tool APIs
app/clients/         Java HTTP client
app/store/           AgentRun / AgentStep persistence
```

## Run

```bash
py -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
uvicorn app.main:app --host 0.0.0.0 --port 8085
```

Health:

```text
GET http://127.0.0.1:8085/health
```

## Environment

```text
FREE_AGENT_APP_PORT=8085
FREE_AGENT_JAVA_BASE_URL=http://free-gateway:8080
FREE_AGENT_JAVA_TIMEOUT_SECONDS=30
```

Do not commit tokens or credentials.

'## Identity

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

## Deployment'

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
### 一次性数据迁移
`summary.elementCount` 已改名为 `topLevelElementCount`，历史 Run 与消息已迁移：

```powershell
python scripts/migrate_summary_field.py           # dry run
python scripts/migrate_summary_field.py --apply   # 执行
```

脚本幂等、保持 TTL，只改 Agent 状态，不触碰业务数据。
