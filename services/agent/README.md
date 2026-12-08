# free-agent（8085）

Agent 编排服务：ReAct 图、工具调用、run 状态、SSE。设计说明与全部接口契约见
[docs/agent.md](../../docs/agent.md)，平台层面的约定见 [docs/architecture.md](../../docs/architecture.md)。

## 职责边界

- **做**：意图判定、工具编排、页面的 plan / confirm / generate / modify 流程、run 状态与 SSE、会话与并发位。
- **不做**：业务数据读写、权限判断、页面渲染与版本管理 —— 这些全部在 Java 侧，通过带调用方
  `Authorization` 的工具 API 访问（`src/free_agent/clients/java.py`）。本服务不连业务库。

## 目录

```text
src/free_agent/
├── main.py          FastAPI 入口；四个异常处理器把「/api/* 恒 200 + 信封」钉死
├── config.py        FREE_AGENT_* 配置；.env 候选锚定仓库根（FREE_AGENT_ENV_FILE 可覆盖）
├── mcp_server.py    只读 MCP Server（stdio / sse），暴露 search_knowledge / get_page / list_components / list_metrics
├── api/             runs.py 路由 + SSE、health.py、envelope.py 信封
├── agent/           graph.py（有界 ReAct 图）、service.py（编排）、run/会话/分组/配额状态
└── clients/         java.py（工具 API + X-Trace-Id 透传）、llm.py（可选的路由决策模型）
tests/               82 个用例，全部用替身隔离（无网络、无 Redis）
```

## 本地跑

```powershell
pip install -e "services/agent[dev]"     # 在仓库根执行；不要 pip install -e .（根无 [project]）
free-agent                               # 读 FREE_AGENT_APP_PORT，默认 8085
python -m free_agent.main                # 等价
uvicorn free_agent.main:app --reload --port 8085   # 开发期，端口由 CLI 决定，不吃上面的变量
```

`GET /health` 恒 200（只要进程在），不探 Redis / Java —— 它只是存活探针，不是就绪探针。
