# free-agent（8085）内部机制

平台位置、信封与错误码见 [architecture.md](architecture.md)。本文只讲 Agent 自己的东西：
路由、SSE、run 状态机、ReAct 图的判定顺序、以及那些「不这样写就会出错」的地方。

## 1. 入口与配置

| 用法 | 端口从哪来 |
| --- | --- |
| `free-agent`（控制台脚本，镜像 CMD 用它） | `FREE_AGENT_APP_PORT` |
| `python -m free_agent.main` | `FREE_AGENT_APP_PORT` |
| `uvicorn free_agent.main:app --reload --port 8085` | **uvicorn CLI 自己决定**，不读上面的变量 |

`config.py::_env_files()` 按 `FREE_AGENT_ENV_FILE` → 仓库根 `.env` → `cwd/.env` 的顺序找配置，
后出现的覆盖前面的。之所以不用 pydantic 默认的 `env_file=".env"`：那是相对 CWD 解析的，
从 `services/agent` 启动就读不到仓库根的 `.env`，`java_base_url` 会静默回落成 Docker 服务名
`http://free-gateway:8080`，然后 `getaddrinfo failed`。`get_settings()` 是 `lru_cache`，
**改配置必须重启**。

## 2. 路由

HTTP 方法刻意全是 POST（除 `GET /health` 与两个 GET 查询），入参统一走 JSON body，避免查询串编码问题。

| 路由 | 入参 | 出参 `data` |
| --- | --- | --- |
| `GET /health` | — | `{status, service}`，恒 200，不探 Redis/Java |
| `POST /api/agent/conversations` | `title?, pageId?` | `AgentConversation` |
| `POST /api/agent/conversations/list` | `page, pageSize, groupId?, includeArchived?` | `{list, total, page, pageSize}` |
| `GET  /api/agent/conversations/{id}` | — | `{conversation, messages, lastRunStatus}`（`model_dump(by_alias=True)`） |
| `POST /api/agent/conversations/{rename,archive,move,delete}` | `id` + 各自字段 | 更新后的会话 / `{id, deleted}` |
| `POST /api/agent/conversation-groups/{create,list,update,reorder,delete}` | 见 `models.py` | 分组 / `{list,total}` / `{id,deleted,movedConversationIds}` |
| `POST /api/agent/runs` | `AgentRunRequest` | `AgentRun`（非流式，跑完才返回） |
| `POST /api/agent/runs/list` | `page, pageSize, status?` | `{list,total,page,pageSize}`，`result` 只留 `agent.kind/summary` |
| `GET  /api/agent/runs/{id}` | — | `AgentRun` 全量 |
| `POST /api/agent/runs/{id}/approve` | `name?, description?, pageId?` | 更新后的 `AgentRun`（带 `savedPageId`） |
| `POST /api/agent/runs/{id}/publish` | `env: test\|pre\|prod` | 更新后的 `AgentRun`（`published=true`） |
| `POST /api/agent/runs/{id}/cancel` | — | 当前 `AgentRun` |
| `POST /api/agent/stream` | `AgentRunRequest` | SSE（见下节） |

路由前缀用 `/conversation-groups` 而不是 `/conversations/groups`：后者会和 `GET /conversations/{id}`
的路径变量打架。

### `AgentRunRequest`

| 字段 | 约束 | 说明 |
| --- | --- | --- |
| `goal` | 1–4000 字符 | 用户这句话本身，是唯一的意图来源 |
| `pageId` | 可选 | 有值时首轮先 `get_page` |
| `pageSchema` | 可选 | 前端当前画布内容；也用于 `modify` 无 `pageId` 的场景 |
| `baseVersion` | 可选 | `approve` 时做乐观并发校验（库里版本不一致 → 400/code 1200「页面已被修改」） |
| `mode` | `auto` / `create` / `modify` | `create`/`modify` 是调用方**明确表态**，优先于模型判断 |
| `conversationId` | 可选 | 带上就复用该会话的历史、上次产物与图片去重状态 |
| `imageIds` | 最多 4 个 | 只透传 id，不碰图片字节；决策用的 LLM **不带图** |
| `resendImages` | 默认 false | true 时强制重发本会话已用过的参考图 |

## 3. SSE 契约

`POST /api/agent/stream` 返回 `text/event-stream`，`data` 永远是 JSON 信封：

| event | 何时发 | `data` |
| --- | --- | --- |
| `run.started` | 建好 run、进图之前 | `{runId, goal, conversationId}` |
| `step.progress` | 工具开始前 / 页面生成期间约 0.5s 一条（不落库） | `{type:"step.started", tool, index}` 或 `{type:"tool.progress", tool, phase, reasoningChars, contentChars, elapsedMs, preview}` |
| `step.completed` | 每完成一个工具调用 | `AgentStep`（`index/tool/status/detail/latencyMs`） |
| `ping` | 每 15 秒无事件时 | `{}`（空信封） |
| `run.completed` | 终态 `succeeded` | 完整 `AgentRun` |
| `run.failed` | 其它终态（failed / cancelled） | 信封 `code=1200`，`data` 里是完整 `AgentRun` + `runId` |

为什么要有 `run.started`：`runId` 是前端上报采用率、取消运行、回查状态的唯一句柄，必须在第一个 token
之前就交给前端（`check_stream_abort.py` 就是靠它断流后回查）。

为什么 ping 要包成信封：客户端统一按 `data.code` 解析，裸 `ping` 文本会让它抛解析异常。

**并发超限不走 SSE**：闸门在返回 `EventSourceResponse` 之前，超限直接返回普通 JSON
（HTTP 200 + `code 1200`），前端不必先解析流才知道被拒。

## 4. run 状态机

```text
running ──action=final──────────────────► succeeded
   │
   ├─ state.error / 空页面 ───────────────► failed（answer 前缀「执行失败：」）
   ├─ cancel API ───────────────────────► cancelled（error「运行已取消」）
   ├─ 客户端断流（CancelledError/GeneratorExit）─► cancelled（error「客户端断开连接」）
   └─ 进程崩溃/重启（无人续写） ──────────► failed（读时对账，见下）
```

三个容易踩的点：

1. **`finally` 里兜底**：Starlette 在客户端断开时关闭 async generator，抛的是 `GeneratorExit` 而不是
   `CancelledError`。没有这个兜底，run 会永远停在 `running`，把会话卡死。
2. **读时对账**（`_reconcile`）：`GET /runs/{id}` 与 `/runs/list` 发现 `running` 但本进程没有活跃 task、
   且创建时间超过 10 分钟（`STALE_RUN_SECONDS`）时，改成 `failed` + 「运行中断：服务重启或连接中断」。
   为什么放读时：进程崩了就没人写回，只能靠读的人修正。
3. **区分取消与断流**：两者都进同一段 `except`，靠 `run_registry.was_cancelled(runId)` 这个标记区分
   文案，否则用户点「停止」会看到「客户端断开连接」。

`approval_required`：只要 `result.schema` 存在就置 true，`approve` 成功后置 false。它驱动前端
「保存到页面」按钮的可见性。

**空页面必判失败**：`_empty_page_reason` 认为 `page_draft` / `page_modify` 产出没 schema、或 `elements`
为空就是失败。否则用户会把一张空画布「保存」下去，后端校验虽然过了，人看到的是白屏。

## 5. ReAct 图与决策顺序

图很小：`START → reason →(act)→ reason → … → END`，`max_iterations` 默认 4（图构造时 `max(1, n)`）。

`_reason` 的判定顺序**就是语义优先级**，改这里等于改产品行为：

1. `state.error` 或迭代到上限 → `final`。
2. `pageId` 存在且首轮且没有 `baseSchema` → `get_page`（先把当前页面读进上下文）。
3. `_forced_action`：`mode=modify` → `modify_page`（一次即终）；`mode=create` → `plan_page` →
   `confirm_plan` → `generate_page` → 终。**只认调用方的显式意图**，不猜措辞。
4. `_page_continuation`：`wantsPage` 一旦置位，`plan → confirm → generate` 由代码推完。为什么不交给模型：
   模型第二次表态会摇摆，把 run 卡在「规划完成但没生成」这种半成品状态。
5. LLM 决策（`FREE_AGENT_LLM_*` 配齐才启用）：`_advance_phase` 把模型的意图校正成合法序列 ——
   没规划就要求生成 → 插 `confirm_plan`；想重复已执行的动作 → 不执行；没有 `pageId` 想 `get_page` → 跳过。
6. 兜底 `_fallback_action`：没有 LLM 时只做一次 `search_knowledge` 然后收尾，**绝不凭猜生成页面**。

历史包袱：早期用关键字词表判意图，已删除。词表只能穷举措辞（「帮我做一个页面」不在任何词表里），
而且几张表之间会互相矛盾。

### 工具与一次性

| 工具 | Java 调用 | 超时 | 备注 |
| --- | --- | --- | --- |
| `get_page` | `GET /api/pages/detail` | 30s | 没有 `pageId` 时**不调用**（否则 Java 回 `1001 缺少必需参数: 'id'`，用户无法处理） |
| `search_knowledge` | `POST /api/knowledge/search` | 30s | `page=1, pageSize=5` |
| `list_components` | `POST /api/knowledge/components/list` | 30s | **不传 keyword**：把 goal 当关键字会把 55 个组件过滤成 0 个 |
| `list_metrics` | `POST /api/knowledge/metrics/list` | 30s | `pageSize=50` |
| `plan_page` | `POST /api/ai/page/plan` | 150s | 产出 `planId` + `plan` |
| `confirm_plan` | `POST /api/ai/page/plan/confirm` | 30s | 缺 plan 时直接报错终止，不硬凑 |
| `generate_page` | `POST /api/ai/page/generate`（SSE 消费） | 240s | 必须已有 `planId` 且已 confirm |
| `modify_page` | `POST /api/ai/chat/stream`（SSE 消费） | 240s | 需要 `baseSchema` 或 `pageId` |

同一个工具在一次 run 里**只执行一次**（`_advance_phase` 用 observations 里的 tool 集合判重）：
每个工具都以同一个 goal 为参数，第二次调用不可能拿到新信息，只会烧 token。

重试策略（`_call` + `_is_transient`）：只对读类工具与 `plan_page`/`confirm_plan`/`modify_page` 重试 **1 次**，
且仅限「上游抖动」——`code=5000`（网络/非 JSON/5xx）或 `code=1200` 且 message 命中
`连接失败/超时/繁忙/暂不可用/稍后重试`。业务拒绝（如 `1100`、`1003`）**不重试**，直接失败。

## 6. schema 处理（三件容易忽略的事）

1. **点号键归一**（`schema.normalize_dotted_keys`）：模型有时吐 `"formItem.name": …` 这种扁平键，
   MongoDB 不接受字段名带点，前端要的是嵌套对象。归一保留叶子值，只改形状。`generate` 与
   `modify` 的产物、以及 `approve` 写库前都过一遍。
2. **区块名回退**（`schema.top_block_names`）：生成结果通常把一切包在一个 `PageContainer` 里，
   可读结构在下一层；模型又常把 `name` 留空、把人类标签放 `config.props.title`。没有这个回退，
   历史消息里每个区块都显示成组件类型（`CardPro, CardPro, CardPro`）。
3. **局部修改继承外壳字段**（`graph._carry_over_layout_fields`）：`overlays`（弹框层）与 `styleSetIds`
   （页面级样式集）是模型从未被要求编辑的大结构，模型漏吐一次就等于删掉整页弹框。
   规则：**模型没给这个字段**才从基线继承；模型显式给了空数组则尊重（用户可能真想删掉）。

`result` 的统一形状：`{…工具原始摘要, agent: {kind, summary, artifacts}}`。
`kind` ∈ `page_draft | page_modify | plan | search | components | metrics | page | noop`，
`summary` 给列表/气泡用（小、稳定），`artifacts` 给「查看详情」用（schema/diff/validation/plan/citations）。
摘要里的校验计数只在验证真的跑了才出现 —— 无条件塞进去会造出「已校验」的假象。

## 7. 参考图

只透传 id（`imageIds`），字节不经过本服务。三个设计决定：

1. **默认不重发**：同一会话里**已成功用过**的图，后续轮不再发给 Java（每张图每轮约 2k token）。
   `resendImages=true` 才全发。判据是 `_already_seen_images`：只统计 `run_status="succeeded"` 的
   assistant 轮次对应的 user 消息 —— 失败轮次没把图用起来，重试必须再带。
2. **写入时抓元数据快照**：消息落库时把 `filename/contentType/size/width/height/expiresAt` 存下来
   （`AgentMessage.images`），读历史零额外请求。图片本身 7 天后从 free-ai 消失，快照留着才能渲染
   「已过期：uimock.png」而不是一片空白。单张取不到只降级成「只有 id」，不影响 run。
3. **历史里标出「附带参考图」**：历史是纯文本，不给标记的话，后续轮模型不知道「按截图改」有图可依。

`imageIds`（内部去重依据）与 `images`（展示快照）并存，前者不是后者的投影。

## 8. 会话、消息与分组

| 行为 | 关键决定 |
| --- | --- |
| 列表排序 | ZSET score = `updated_at`，只有**追消息**才刷新 |
| 改名 / 归档 / 移动 / 软删 | 走 `_persist()`，只覆盖字段、**不动 score**（否则改个名就把会话顶到最前） |
| 软删 | `deleted=true` + `deleted_at`，读时默认过滤；重复删除幂等成功（用 `include_deleted=True` 先读） |
| 归档 | 只影响默认列表，`includeArchived=true` 可见；显式传值而非「切换」，重放同一请求结果一致 |
| 删除分组 | 把组内会话 `group_id` 置空，**绝不连带删会话**；返回被移动的会话 id |
| 分组上限 | 每用户 50 个，且同名校验；`sort_order` 由 reorder 整体重写 |
| 越权 | 不存在与越权同文案同 code（1100），防枚举 |

消息只存**文本**（`content`）+ 结构化快照（`kind/summary/run_status/images`），不存 schema 本体 ——
schema 在 run 的 `result.agent.artifacts` 里，消息只留可读摘要和 `run_id` 指针。

`messages` 上限 100 条（`LTRIM`），历史回放给模型的窗口是最近 **10 条**（`HISTORY_WINDOW`）。

## 9. 并发配额

- 键 `free-agent:lock:run:{userId}`，ZSET，member=本次占位 token，score=过期时间戳(ms)。
- 三个 Lua 脚本保证原子：`acquire`（清理过期、判断上限、写入、pexpire）、`renew`、`release`。
  `acquire` 里还会 `TYPE` 检查并在类型不对时 `DEL`：老版本可能在这个键上留过别的类型。
- 上限 `FREE_AGENT_MAX_CONCURRENT_RUNS_PER_USER`（默认 3）**必须与 Java 的
  `ai.limits.max-streams-per-user` 一致**：这里放过的 run 会去占 free-ai 的一个生成流。
- 每推进一步续期一次；TTL 900s 只需覆盖单步最长耗时（`generate` 240s）。进程崩了靠 TTL 回收。
- 未配 Redis 或 Redis 出错 → 退化为进程内计数（单实例仍有上限），日志 WARNING。
- 超限语义：**不排队**。一个 run 动辄几分钟，排队只会让用户干等，直接 1200 让他等一个完成再来。

## 10. Java 客户端契约

`clients/java.py` 是唯一出口，特点：

- 每个方法对应一个 Java 路径（见第 5 节表），**统一读 `body.code`**：`code != 0` 一律抛
  `JavaToolError(code, message)`，绝不把业务错误当成功返回。
- 报错必须带 `method + path + base_url`；主机名解析失败额外补一句「宿主机请把
  `FREE_AGENT_JAVA_BASE_URL` 设成 `http://127.0.0.1:8080`」——只写「Java 工具调用失败」时，
  `getaddrinfo` 这种问题根本看不出在连哪个地址。
- SSE 消费（`generate_page` / `modify_page`）：逐行解析 `event:` / `data:`，只在**空行**时结算一个事件；
  `event: error` 抛 `JavaToolError(1200, …)`，`event: done` 取 `data.result`；流结束仍没 `done` → 报错。
- `get_image_detail` 对 `1100/1002/5000` 返回 `None`（图片过期/删除/上游不可用都算正常降级），
  其它错误照常抛。
- 追踪头 `X-Trace-Id` 走 `contextvars`（`trace_scope`），见 [architecture.md §5](architecture.md)。

## 11. MCP Server

`python -m free_agent.mcp_server`，只读四个工具（`search_knowledge` / `get_page` / `list_components` /
`list_metrics`），传输 `stdio`（默认）或 `sse`。鉴权：优先取 MCP 请求自带的 `Authorization`，
否则回退 `FREE_AGENT_MCP_TOKEN`，两者都没有才报错。**写页面不通过 MCP 暴露** —— 写操作必须走人工确认流程。

## 12. 已知的技术债

- **配额 Redis 分支零测试**：`test_run_limiter.py` 只覆盖进程内兜底，Lua 脚本没有 `fakeredis` 级别的验证。
- **测试会连真实 Redis**：`main.py` 在 import 时就按 `.env` 配置了 `run_store` / `conversation_store` /
  `run_limiter`。本机 Redis 起着时，跑测试可能往真实的 `free-agent:*` 键里写东西（会话测试里用
  autouse fixture 把 `_redis` 置空自救，`run_store` / `run_limiter` 没有）。
- **`/runs/list` 是 N+1**：先 `ZREVRANGE` 拿 id，再逐个 `GET`；run 多了会慢，且 `total` 是过滤后的长度
  而不是 `ZCARD`。量级还小，先不动。
- **`approve` 的乐观并发只覆盖「有 `baseVersion`」的情况**：没有该字段就不校验，直接覆盖。
- **`get_page` 的 `elementsMap` 与 `elements` 可能不一致**：本服务不做一致性校验，交给 Java。
