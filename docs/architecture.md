# 系统全景与跨服务契约

## 1. 这套 Python 服务在平台里的位置

FreeCode 平台有两套后端：Java（`be-free-code` 仓，业务与权限）和本仓（Python，Agent 编排 + OCR 推理）。
两者是**同一平台的协作者**，不是主从：

```text
浏览器 / 编辑器插件
        │  JWT
        ▼
free-gateway :8080            ← 唯一鉴权权威：验 JWT、剥掉客户端自带的身份头、注入 X-User-Id
        ├── /api/agent/**     ──► free-agent  :8085   (本仓)  编排、ReAct、run 状态、SSE
        ├── /api/ocr/**       ──► free-ocr    :8086   (本仓)  图片字节 → 文本/行/置信度
        ├── /api/ai/**        ──► free-ai     :8083   (Java)  规划 / 生成 / 流式对话
        ├── /api/pages/**     ──► free-page   :8082   (Java)  页面读写与发布
        └── /api/knowledge/** ──► free-knowledge :8084 (Java) 检索、组件目录、指标
```

**边界是硬性的**（见根 `README.md` 的 Boundaries）：

| 谁 | 负责 |
| --- | --- |
| Python | Agent 循环、工具选择、run 状态、SSE；OCR 推理（无状态） |
| Java | 业务能力、权限、ACL、写操作、审计、页面渲染、切块、版本、任务队列 |

因此 Python **不连业务 MySQL / MongoDB**，也不碰 Redis 里的业务数据。调用业务能力只有一条路：
带调用方 `Authorization` 打 Java 的工具 API（`free_agent/clients/java.py`），权限判断始终留在 Java。

本仓唯一的 Redis 用途是**存 Agent 自己的运行状态**（run、会话、并发位），见第 6 节 —— 它与业务库无关，
清空只会丢会话历史，不会损坏业务数据。

## 2. 一次「生成页面」的完整调用链

```text
POST /api/agent/stream  {goal, pageId?, conversationId?, imageIds?, mode}
  │  gateway 注入 X-User-Id，转发 Authorization
  ▼
free-agent
  ├─ 并发闸门 acquire（Redis ZSET，单用户 3 个）
  ├─ 建 AgentRun（run.id 即本次运行的追踪 id）
  ├─ ReAct 图
  │    ├─ get_page          → GET  /api/pages/detail
  │    ├─ search_knowledge  → POST /api/knowledge/search
  │    ├─ list_components   → POST /api/knowledge/components/list
  │    ├─ list_metrics      → POST /api/knowledge/metrics/list
  │    ├─ plan_page         → POST /api/ai/page/plan        (150s 超时)
  │    ├─ confirm_plan      → POST /api/ai/page/plan/confirm (30s)
  │    ├─ generate_page     → POST /api/ai/page/generate    (SSE 消费，240s)
  │    └─ modify_page       → POST /api/ai/chat/stream      (SSE 消费，240s)
  └─ 每个状态都落 Redis，并实时推 SSE：run.started / step.completed / ping / run.completed | run.failed
        │
        ▼ 用户确认
POST /api/agent/runs/{id}/approve  → /api/pages/create + /api/pages/update（或直接 update）
POST /api/agent/runs/{id}/publish  → /api/pages/publish
```

两个「重」接口（`page/generate`、`chat/stream`）在 Java 侧是 SSE，Python 侧用 `httpx` 流式读行、
只认 `event: done` 里的 `result`；`event: error` 直接转成 `JavaToolError(1200, message)`。

## 3. 响应约定：两个服务刻意不一致

| | `free-agent` | `free-ocr` |
| --- | --- | --- |
| HTTP 状态码 | **恒 200**（含未认证、资源不存在、参数错、未预期异常） | 真实状态码：401 / 413 / 422 / 429 / 503 |
| 业务成败看 | `body.code` | 状态码，`code` 只是补充 |
| 包体 | `{code, message, data}` | 成功是业务体；失败是 `{code, message, detail?}` |

为什么 Agent 恒 200：它与 Java 服务（`GlobalExceptionHandler` 每个 handler 都是 `@ResponseStatus(OK)`）
同处一条前端调用链上。前端统一拦截器里有 `if (!response.ok) 当网络异常` 的判断，一旦 Agent 回 404，
「会话不存在」会显示成「网络故障」，后端的 message 也一起丢掉。`main.py` 里四个异常处理器
（`RequestValidationError` → 1001、`AgentApiError` → 自身 code、`StarletteHTTPException` → 1100/1001、
`Exception` → 5000）把这条约定钉死。

OCR 保留真实状态码是因为它要给调用方**可编排的重试语义**：429 该退避、503 该等就绪、413 该换图，
压成 200 只会让调用方自己解析字符串。`AgentApiError.status_code` 在 Agent 侧降级为「语义标签」，
只用于日志与测试分类，不驱动响应。

## 4. 错误码

| code | 语义 | 谁在用 | 典型 message |
| --- | --- | --- | --- |
| `0` | 成功 | 两者 | `ok` |
| `1001` | 参数校验失败 / 请求体非法 | 两者 | `参数校验失败`（Agent，`data` 里带 pydantic 错误明细） |
| `1002` | 未认证 / 无法识别身份 | Agent；OCR 的 `X-Internal-Token` 不匹配 | `无法识别用户身份，请重新登录` |
| `1100` | 资源不存在或无权访问 | Agent | `运行记录不存在`、`会话或分组不存在，或无权访问`、`接口不存在` |
| `1200` | 业务拒绝（并发上限、无草稿可存、无可取消任务、下游失败） | Agent | `同时进行的 Agent 任务已达上限（3 个）…` |
| `1203` | 依赖未就绪 | **仅 OCR** | `OCR 引擎未就绪，请稍后重试` |
| `5000` | 服务端异常 / 上游不可用 | 两者 | `服务端异常`、`Java 工具调用失败（POST /api/ai/page/plan → …）` |

序号资源是有意分配的：1203/1204 在 Java 侧已被 OCR 占用，知识库的语雀同步用 1205/1206，
新增错误码前先对齐平台编号，别在 Python 侧随手取号。

## 5. 身份与追踪

**身份**：只信 `X-User-Id`。它由 gateway 在验完 JWT 后注入，且 gateway 会剥掉客户端自带的同名头。
`Authorization` 只用于向 Java 透传（Java 侧再验一遍）。`FREE_AGENT_ALLOW_DECODED_JWT_FALLBACK=true`
时允许直接解 JWT 的 `sub`（**不验签**），仅用于本机直连 8085 调试，部署环境必须为 false。

「不存在」与「越权」共用同一句文案与同一个 code（1100），否则调用方可以靠响应差异枚举别人的会话 / 分组 id
（`api/runs.py::_conversation_error`）。

**追踪**：`AgentRun.id` 同时是追踪 id。

```text
前端拿到 runId
   │  free-agent 调 Java 时带 X-Trace-Id: <runId>     (clients/java.py::trace_scope)
   ▼
free-ai  UserContextInterceptor → TraceContext(ThreadLocal)
   ▼
ai_gen_metrics.traceId = runId
   ▲
   │  用户在前端点「采用」时回传同一个 runId
   └── 采用率（adoptedRate）精确命中那次生成
```

实现细节：追踪 id 放 `contextvars.ContextVar` 而不是 client 实例字段 —— 并发 run 各是一个 asyncio task，
ContextVar 天然按 task 隔离；挂实例上会串号。id 为空时**不发**这个头（发空值会在 free-ai 日志里刷空行）。
副作用：`generate_page` / `modify_page` 之外的普通 HTTP 调用也带这个头，便于串联排查。

## 6. 状态存在哪

只有 Agent 需要状态；OCR 完全无状态（不落盘、不连库）。

| Redis 键 | 类型 | 内容 | TTL |
| --- | --- | --- | --- |
| `free-agent:run:{runId}` | String(JSON) | `AgentRun`（含 steps / result / answer） | 30 天 |
| `free-agent:runs:user:{userId}` | ZSET | member=runId，score=created_at 时间戳 | 30 天 |
| `free-agent:conversation:{id}` | String(JSON) | `AgentConversation`（含 archived / deleted / group_id） | 30 天 |
| `free-agent:conversations:user:{userId}` | ZSET | member=会话 id，score=updated_at（决定列表顺序） | 30 天 |
| `free-agent:conversation:{id}:messages` | LIST | `AgentMessage` JSON，`LTRIM -100 -1` 只留最近 100 条 | 30 天 |
| `free-agent:conversation-group:{id}` | String(JSON) | 分组 | 30 天 |
| `free-agent:conversation-groups:user:{userId}` | ZSET | member=groupId，score=sort_order | 30 天 |
| `free-agent:lock:run:{userId}` | ZSET | member=run token，score=过期时间戳(ms) | pexpire = TTL |

约定：

- 未配置 `FREE_AGENT_REDIS_URL` 或运行期 Redis 出错时，全部退化为**进程内字典**，并在日志里 WARNING。
  单实例开发可用，多副本会各算各的（会话列表不一致、并发上限翻倍）。
- 所有存储写失败都只记 WARNING，**不阻塞 run**：状态存储不该把一次生成搞挂。
- `messages` 有 100 条上限，`LTRIM` 在每次写入时做；会话列表的 `updated_at` 只在**追加消息**时刷新，
  改名/归档/移动/软删走 `_persist()`，刻意不动排序（否则改名会把会话顶到最前）。

## 7. 部署形态

- 两个服务独立打包、独立镜像、独立部署，互相**不 import**，只走 HTTP/JSON 契约（`docker/*.Dockerfile`，
  构建上下文是仓库根）。
- 生产**不 publish 宿主端口**，只经 gateway 暴露 `/api/agent/**`。防护靠部署边界，不靠应用内网段判断。
- `free-ocr` 必须单 worker：并发信号量与引擎锁都是进程内的，`--workers > 1` 会重复加载模型且撑破并发上限。
- 健康检查：`GET /health`。Agent 恒 200（只要进程在）；OCR 引擎没就绪时 **503** 并带 `warmed` / `detail`，
  可直接当 readiness probe 用。

## 8. 跨服务不变量（改代码时别破坏）

1. Python 不直连业务库；所有业务读写都带调用方 `Authorization` 走 Java。
2. `/api/*` 的业务错误一律由信封表达；Agent 侧任何路径都不得返回非 200 的 HTTP 状态。
3. `run.id` 必须一路透传到 free-ai（`X-Trace-Id`），否则采用率统计断链。
4. 会话 / 分组的所有权校验统一走「不存在与越权同文案」，不要为了排查方便把内部 `LookupError` 文案透传出去。
5. 并发闸门必须在**建 run 之前**：超限时不能留下一条注定失败的 run 记录。
6. 写页面（create / update / publish）只发生在 `approve` / `publish` 两个人工确认接口里，MCP Server 只读。
