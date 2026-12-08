# free-code-python

FreeCode 平台的 Python 侧服务集合（单仓多服务）。Java 侧在同一平台的 `be-free-code` 仓库。

| 服务 | 端口 | 目录 | 职责 |
| --- | --- | --- | --- |
| `free-agent` | 8085 | `services/agent` | Agent 编排：ReAct 图、工具调用、run 状态、SSE |
| `free-ocr` | 8086 | `services/ocr` | OCR：图片字节 → 文本 / 行 / 置信度，无状态、不落盘、不连库 |

两个服务**独立打包、独立镜像、独立部署**，互相不 import，只通过 HTTP/JSON 契约通信。

更细的文档在 [`docs/`](docs/README.md)：系统全景与跨服务契约（[architecture](docs/architecture.md)）、
Agent 内部机制（[agent](docs/agent.md)）、OCR 实现笔记（[ocr](docs/ocr.md)）、
开发/部署/排障（[operations](docs/operations.md)）、设计与踩坑记录（[lessons](docs/lessons.md)）。

## Boundaries

```text
Python: Agent loop, tool selection, run state, SSE
        OCR inference (image bytes -> text), stateless
Java:   business capabilities, permissions, ACL, writes, audit,
        page rendering, chunking, versioning, task queue
```

Python **must not** connect to business MySQL/MongoDB. All business access goes through
Java tool APIs and forwards the caller's authorization. The only Redis this repo touches is
the Agent's **own** state (runs, conversations, per-user concurrency slots) — see
[architecture.md §6](docs/architecture.md); clearing it loses chat history, not business data.

## Layout

```text
services/
├── agent/                        free-agent，8085
│   ├── pyproject.toml            package free_agent
│   ├── README.md                 服务级说明（职责、目录、本地入口）
│   ├── src/free_agent/
│   │   ├── py.typed              标记本包内联类型，下游 mypy 可见
│   │   ├── main.py               FastAPI 入口（校验错误 → 1001 信封；AgentApiError → 对应 HTTP/code）
│   │   ├── config.py             env 驱动配置（FREE_AGENT_ 前缀）
│   │   ├── mcp_server.py         只读 MCP Server（stdio / sse）
│   │   ├── agent/
│   │   │   ├── graph.py          有界 ReAct 图：守卫 → 显式 mode → LLM 决策 → 降级兜底
│   │   │   ├── service.py        编排：run / stream / approve / publish，result.agent 契约
│   │   │   ├── models.py         Run / Step / Message / 请求 DTO
│   │   │   ├── registry.py       运行中任务的注册与取消
│   │   │   ├── quota.py          单用户并发位（Redis ZSET，未配置 Redis 时退化为进程内）
│   │   │   ├── store.py          Run 持久化（Redis）
│   │   │   ├── conversation_store.py  会话与消息（Redis）
│   │   │   ├── schema.py         dotted-key 归一、区块名提取
│   │   │   └── diff.py           PageSchema 差异
│   │   ├── api/
│   │   │   ├── runs.py           /api/agent/** 路由与 SSE
│   │   │   ├── health.py         /health
│   │   │   └── envelope.py       统一响应与 AgentApiError
│   │   └── clients/
│   │       ├── java.py           调 Java 工具 API（转发调用方 Authorization）
│   │       └── llm.py            LLM 路由决策（可选，未配置则退化为兜底）
│   └── tests/
└── ocr/                          free-ocr，8086
    ├── pyproject.toml            package free_ocr
    ├── src/free_ocr/
    │   ├── main.py               /ocr、/health、/version
    │   ├── config.py             FREE_OCR_* 配置
    │   ├── schema.py             请求/响应契约
    │   ├── engine.py             RapidOCR / PaddleOCR / Null + 输出解析
    │   └── errors.py             413/422/429/503/401 统一错误体
    └── tests/

docs/                             设计说明、契约与运维手册（入口：docs/README.md）
├── architecture.md               系统全景、调用链、错误码、Redis 键、追踪
├── agent.md / ocr.md             agent 内部机制 / OCR 实现笔记
├── operations.md                 环境、测试、lint、镜像、脚本、排障
├── lessons.md                    设计决策与踩坑记录
└── eval/                         评测产物（compare-report-2.md / .json）

docker/
├── agent.Dockerfile              构建上下文 = 仓库根
└── ocr.Dockerfile

.dockerignore                     构建上下文排除 .venv/.uv-cache/.git/.env 等
pyproject.toml                    仓库根：只放 ruff / pytest / mypy 工具配置（不是安装包）
scripts/                          运维与联调脚本（读环境变量，不写死凭据）
```

`free_ocr` 的接口契约与错误码见 `services/ocr/README.md`；两个服务的实现细节在 `docs/` 下。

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

已有评测结果：[docs/eval/compare-report-2.md](docs/eval/compare-report-2.md)（与 `.json` 同名，10 条用例对比）。

## Run

每个服务独立安装。**不要在仓库根 `pip install -e .`**（根 pyproject 只有工具配置）。

```bash
py -3.12 -m venv .venv
.venv\Scripts\activate

pip install -e "services/agent[dev]"
pip install -e "services/ocr[rapidocr,dev]"    # OCR 需要 Python < 3.13（onnxruntime 限制）
```

> Python 版本：`free-agent` 3.11+ 即可；`free-ocr` 的 `rapidocr-onnxruntime` 要求 **< 3.13**，
> 所以统一用 3.12 最省心。

`free-agent` 有两个等价入口，都用 `FREE_AGENT_APP_PORT`（来自 `.env`，默认 `8085`）：
端口只有这一个真源。

```bash
free-agent                  # console script，镜像也用它
python -m free_agent.main   # equivalent
```

日常开发用 uvicorn CLI，它自己决定端口并带热重载：

```bash
uvicorn free_agent.main:app --reload --port 8085
```

`FREE_AGENT_APP_PORT` 在这条路径上**不生效**：uvicorn CLI 自己管端口，请显式传 `--port`
（或设 `UVICORN_PORT`），并保持与 `.env` 一致。

`free-ocr` 同理：

```bash
free-ocr                                  # 读 FREE_OCR_APP_PORT，默认 8086
python -m free_ocr.main                   # equivalent
uvicorn free_ocr.main:app --port 8086     # 开发期，端口由 CLI 决定
```

Health：

```text
GET http://127.0.0.1:8085/health      # agent
GET http://127.0.0.1:8086/health      # ocr（未就绪返回 503，含 warmed/detail）
```

跑测试与静态检查（根目录一次覆盖两个服务）：

```bash
pytest                      # services/agent/tests + services/ocr/tests
pytest services/ocr/tests   # 只跑 OCR
ruff check .                # lint（isort 已声明 free_agent / free_ocr 为 first-party）
mypy                        # strict；files/mypy_path 已在根 pyproject 里配好
```

> `ruff format` 未纳入门禁：历史代码是手工排版的，`ruff format --check` 会报二十多个文件，
> 不要顺手全量格式化（diff 会淹没有效改动）。细节见 [docs/operations.md §3](docs/operations.md)。

## Docker

构建上下文是仓库根，每个服务一个 Dockerfile：

```bash
docker build -f docker/agent.Dockerfile -t free-code-python/agent .
docker build -f docker/ocr.Dockerfile   -t free-code-python/ocr   .
```

⚠️ 内网常对 `docker.io/python:3.12-slim` 返回 403，请改用可用 registry 并建议 pin digest。

## Environment

全部变量与默认值见 [`.env.example`](.env.example)（两个服务共用一个 `.env`，各自前缀互不干扰）：

```text
# free-agent（8085）
FREE_AGENT_APP_PORT=8085
FREE_AGENT_JAVA_BASE_URL=http://free-gateway:8080
FREE_AGENT_JAVA_TIMEOUT_SECONDS=30
FREE_AGENT_REDIS_URL=redis://127.0.0.1:6379/0
FREE_AGENT_MAX_CONCURRENT_RUNS_PER_USER=3
FREE_AGENT_RUN_LOCK_TTL_SECONDS=900

# free-ocr（8086）
FREE_OCR_APP_PORT=8086
FREE_OCR_ENGINE=rapidocr
FREE_OCR_MAX_CONCURRENCY=2
FREE_OCR_INTERNAL_TOKEN=
```

`.env` 的候选顺序是 `FREE_AGENT_ENV_FILE`/`FREE_OCR_ENV_FILE` → **仓库根 `.env`** → 当前工作目录 `.env`，
所以从哪个目录启动都不影响配置（细节见 [docs/operations.md](docs/operations.md)）。

Do not commit tokens or credentials.

## Concurrency

单用户同时最多 **3** 个 Agent 任务（`FREE_AGENT_MAX_CONCURRENT_RUNS_PER_USER`）：

- 闸门在进入 Agent 循环**之前**：超限直接返回 `{"code":1200,"message":"同时进行的 Agent 任务已达上限（3 个）…"}`，
  不会留下一条注定失败的 run 记录（HTTP 仍是 200，按平台约定）。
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
python -m free_agent.mcp_server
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

