# 设计决策与踩坑记录

这份清单只记「代码为什么长这样」和「曾经踩过什么」。每条都是：**现象 → 原因 → 现在的做法**。
改代码前扫一眼，能少走很多回头路。

## 1. 协议与契约

| 知识点 | 原因 | 现在怎么做 |
| --- | --- | --- |
| Agent 的 `/api/*` **恒返回 HTTP 200** | 平台约定（Java 侧每个 handler 都是 `@ResponseStatus(OK)`）。真实状态码会被前端统一拦截器的 `if (!response.ok)` 当成「网络异常」，连后端 message 一起丢掉 | 四个异常处理器全部包成 `{code,message,data}` 并回 200；`AgentApiError.status_code` 降级为语义标签，只进日志与测试 |
| 参数校验错误的 `data` 必须过 `jsonable_encoder` | pydantic 的 `errors()` 里 `ctx` 可能带 `Exception` 对象，直接塞进 `JSONResponse` 会在序列化时抛 `TypeError`，把 1001 变成 5000 | `main.py::agent_validation_error` 显式编码 |
| 未预期异常也必须 `logger.exception` | 「恒 200」会让真正的 500 在监控里静默消失 | `agent_unhandled_error` 留全栈再回 5000 |
| 框架层 404/405 也要包信封 | 否则前端要为「路径写错」单独做一套处理 | `StarletteHTTPException` → 404 映射 1100，其余 4xx 映射 1001 |
| 「不存在」与「越权」共用一句话 | 文案/错误码有差异就能枚举别人的会话与分组 id | `_conversation_error` 统一 1100 +「会话或分组不存在，或无权访问」，**不透传**内部 `LookupError` 文案 |
| OCR 反过来保留真实状态码 | 调用方要据此编排重试：429 退避、503 等就绪、413 换图 | 压成 200 只会逼调用方解析字符串 |
| SSE 的 ping 包成信封 | 客户端统一按 `data.code` 解析，裸文本会抛解析异常 | `ping_message_factory` 返回 `ok({})` |
| 并发超限不走 SSE | 前端不该先解析流才知道被拒 | 闸门在返回 `EventSourceResponse` 之前，超限是普通 JSON（200 + 1200） |

## 2. Agent 的决策

| 知识点 | 原因 | 现在怎么做 |
| --- | --- | --- |
| **不用关键词词表判意图** | 词表只能穷举措辞（「帮我做一个页面」不在任何词表里），generalize 不了，几张表之间还会互相打架 | 确定性守卫 → 调用方显式 `mode` → LLM → 兜底，四级顺序（`_reason`） |
| `mode=create/modify` 优先于模型 | 调用方的显式表态比模型猜的可靠 | `_forced_action` 先执行，模型只填空 |
| `wantsPage` 置位后由代码推完 plan→confirm→generate | 让模型再表态一次，它会摇摆，把 run 卡在「规划完成但没生成」 | `_page_continuation` 确定性地补齐链条 |
| 模型要求跳过 confirm 时**插入** confirm | free-ai 会拒收未确认的 generate，整个 run 白跑 | `_advance_phase` 把意图校正成合法序列 |
| 同一个工具一次 run 只调一次 | 所有工具都以同一个 goal 为参数，第二次调用不可能有新信息，只烧 token | `_advance_phase` 用 observations 里的工具集合判重 |
| 没有 `pageId` 不调 `get_page` | Java 会回 `1001 缺少必需参数: 'id'`，用户看到一句无法处理的报错 | `_act`/`_advance_phase` 双重守卫，没 id 就跳过 |
| `list_components` **不传 keyword** | 把 goal（「系统里有哪些组件」）当关键字会把 55 个组件过滤成 0 个，然后自信地回答「没有组件」 | 只传分页参数 |
| 局部修改继承 `overlays` / `styleSetIds` | 这两个是模型从未被要求编辑的大结构，漏吐一次就等于删掉整页弹框、丢掉页面级样式 | `_carry_over_layout_fields`：**字段缺省**才继承；显式空数组尊重用户 |
| 重试只针对「上游抖动」 | 业务拒绝（1100/1003）重试多少次都一样，只会拖长失败时间 | `_is_transient`：`5000` 或 `1200` + 瞬态关键词，且每个工具最多 1 次 |
| 空页面判失败 | 模型返回空 schema 时 free-ai 仍报成功，用户会把空画布保存下去 | `_empty_page_reason` → `failed` +「页面生成结果为空」，并关掉 `approval_required` |
| 断流兜底写在 `finally` | 客户端断开时 Starlette 抛的是 `GeneratorExit`，不是 `CancelledError`，run 会永远停在 `running` | `finally` 里若仍是 running，改成 `cancelled` |
| 读时对账（`_reconcile`） | 进程崩溃没人写回状态，前端会无限轮询 | 读 run 时发现「running + 无活跃 task + 超过 10 分钟」→ failed（运行中断） |
| 取消与断流要分开说 | 两者都落进 `CancelledError`，用户点「停止」不该看到「客户端断开连接」 | `run_registry.was_cancelled(runId)` 区分文案 |

## 3. 数据与状态

| 知识点 | 原因 | 现在怎么做 |
| --- | --- | --- |
| 点号键必须归一 | 模型会吐 `"formItem.name": …`；MongoDB 拒绝带点的字段名，前端要嵌套对象 | `normalize_dotted_keys`：generate/modify 产物与 approve 写库前各过一遍 |
| 区块名回退到 `config.props.title` | 模型常把 `name` 留空，历史里于是显示 `CardPro, CardPro, CardPro` | `top_block_names` → `_block_label`（name > title/label/text > type） |
| 改名/归档/移动**不刷新** `updated_at` | 列表按 `updated_at` 排序，改个名就把会话顶到最前 | 整理类操作走 `_persist()`，只有追加消息才走 `save()` 刷新 score |
| 删除是软删，且重复删除要幂等 | Redis 本来就 30 天 TTL，硬删一次误点就丢掉整段对话 | `deleted/deleted_at` 标记；删除前用 `include_deleted=True` 读 |
| 删除分组绝不连带删会话 | 分组只是整理工具 | 组内会话 `group_id` 置空，接口返回被移动的会话 id |
| 消息存元数据快照，不读时回查 | 图片 7 天后从 free-ai 消失，回查只能得到空 | 写入时抓 `filename/size/尺寸/expiresAt`；单张失败只降级成「只有 id」 |
| `image_ids` 与 `images` 并存 | 前者是去重依据（内部），后者是展示依据（对外驼峰） | 两者都落消息，读时不需要额外请求 |
| 参考图默认不重发 | 每张图每轮约 2k token，反复调整时成倍付费 | 只跳过**已成功用过**的图；`resendImages=true` 强制全发；失败轮次不算用过 |
| 历史里标「附带参考图」 | 历史是纯文本，不标的话模型不知道「按截图改」有图可依 | `_history_line` 追加标记 |
| 状态存储失败只记 WARNING | Agent 状态不该把一次生成搞挂 | `store`/`conversation_store` 全部 try/except + WARNING |
| 未配 Redis 时退化为进程内 | 本地开发要能跑起来 | 同时打 WARNING 说明「多副本会各算各的」，别让它在生产静默发生 |

## 4. 可观测性

| 知识点 | 原因 | 现在怎么做 |
| --- | --- | --- |
| `X-Trace-Id` 贯穿 Agent → free-ai | 前端只拿得到 `runId`，拿不到 free-ai 的 `assistantMessageId`；没有这根线，「用户采不采用」永远挂不回生成质量 | `AgentRun.id` 作为追踪 id，`trace_scope` + `ContextVar` 注入到每次 Java 调用 |
| 追踪 id 用 `ContextVar` 而非实例字段 | 并发 run 各是一个 asyncio task，挂 client 实例上会串号；与 free-ai 的 `TraceContext`(ThreadLocal) 同构 | `clients/java.py::trace_scope`，支持嵌套与恢复 |
| 追踪头为空时**不发**该头 | 发空值会在 free-ai 日志里刷出一堆 `X-Trace-Id:` 空行，排查时误导人 | `_sse_headers`/`_request` 里判空 |
| 报错必须带 `method + path + base_url` | 只写「Java 工具调用失败」时，`getaddrinfo` 这类问题看不出在连哪个地址 | `_request` 拼上 `where` 与 `_base_url` |
| DNS 失败要补一句可执行的提示 | `http://free-gateway:8080` 是 Docker 服务名，宿主机必然解析不到；根因通常是 `.env` 没加载 | `_dns_hint` 提示改 `127.0.0.1:8080` 与 `FREE_AGENT_ENV_FILE` |
| 校验计数只在验证真跑过时出现 | 无条件塞 `validated/errorCount` 会造出「已校验」的假象 | `_summarize_generate` / `_page_summary` 里按 `validation` 是否存在判断 |

## 5. 配置与部署

| 知识点 | 原因 | 现在怎么做 |
| --- | --- | --- |
| `.env` 锚定**仓库根** | pydantic 默认的 `env_file=".env"` 相对 CWD，从 `services/agent` 启动就读不到根 `.env`，`java_base_url` 静默回落成 Docker 服务名 | `_env_files()`：`FREE_AGENT_ENV_FILE` → 仓库根 → CWD；OCR 已对齐（`FREE_OCR_ENV_FILE`）；各有回归测试 |
| 端口只有一个真源 | 之前端口散落在 CLI、脚本、配置里，改一处忘一处 | `FREE_AGENT_APP_PORT` / `FREE_OCR_APP_PORT` 只被控制台脚本与 `python -m` 读；用 uvicorn CLI 时显式 `--port` |
| 并发上限要与 Java 对齐 | Agent 放过的 run 会去占 free-ai 的一个生成流，那边超限同样失败 | `FREE_AGENT_MAX_CONCURRENT_RUNS_PER_USER` == `ai.limits.max-streams-per-user` |
| 配额**不排队** | 一个 run 动辄几分钟，排队只会让用户干等，还会把上游超时拖成雪崩 | 超限立刻 1200，让用户等一个完成再来 |
| 并发位每步续期 + TTL 兜底 | run 可能持续数分钟；进程崩了名额不能永久泄漏 | 每推进一步 `renew`，TTL 900s（覆盖 generate 240s） |
| `free-ocr` 必须单 worker | 并发信号量与引擎锁都在进程内，多 worker 会重复加载模型且上限变成 N 倍 | README 与 operations 都写明；扩容加副本 |
| 生产不 publish 端口 | 服务信任 `X-User-Id`（由 gateway 注入并剥离客户端自带值），暴露端口等于允许伪造身份 | 只经 gateway 暴露；`allow_decoded_jwt_fallback` 默认 false |
| OCR 缺依赖也要能启动 | 部署时想先跑通契约、后补模型 | `build_engine` 只用 `find_spec` 探测；缺依赖 → `NullEngine`，`/health` 503 + detail，进程不退 |

## 6. 工具链与 Windows

| 知识点 | 原因 | 现在怎么做 |
| --- | --- | --- |
| ruff 要配 `known-first-party` | ruff 只看仓库根，猜不到 `services/*/src` 下的包是本仓的，会把 first-party 与第三方挤进同一组 | 根 `pyproject.toml` 声明 `free_agent`、`free_ocr` |
| mypy 要开 `pydantic.mypy` 插件 | 响应模型用 `alias + populate_by_name` 构造（`engine_version=`），不开插件时 mypy 只认 alias，报一堆 `call-arg` 假错 | 根配置加 `plugins`、`files`、对两个 OCR 引擎 `ignore_missing_imports` |
| 不给 mypy `files` 等于没入口 | 裸跑 `mypy` 会报 `Missing target module, package, files` | 已加 `files = ["services/agent/src", "services/ocr/src"]` |
| 两个服务的测试文件不能同名 | 测试目录没有 `__init__.py`，pytest 默认 `prepend` 模式，同名模块 `import file mismatch` | `services/ocr/tests/test_ocr_config_env.py` 就是为此改名的 |
| `.ps1` 含中文必须 UTF-8 **with BOM** | PowerShell 5.1 读无 BOM 脚本按 GBK 解码，中文注释变乱码甚至语法错 | `scripts/run-agent.ps1` 保留 BOM；别用会去 BOM 的工具 |
| Python 源文件不需要 BOM | BOM 会让 `ruff format` 每次都报 diff，也让第一行看起来「莫名被改」 | 已清掉仓库里所有 `.py` 的 BOM（`.ps1` 的保留） |
| Windows 上 bind 冲突是 `WinError 10013` | uvicorn 先 `SO_REUSEADDR` 再 bind，地址已被监听时 Windows 返回 `WSAEACCES` 而不是 `WSAEADDRINUSE` | 先查端口占用，别去查 ACL/防火墙 |
| `pip`/`uv` 在受限环境下的两个坑 | 默认 uv cache 目录不可写（`os error 5`），build isolation 会失败 | `UV_CACHE_DIR` 指到仓库内 `.uv-cache/`，`uv pip install --no-build-isolation` |
| `docker build` 拉 `python:3.12-slim` 403 | 内网对 `docker.io` 有限制 | 换可用 registry + pin digest；本地无法验证时可改用 `pip wheel .` 检查 `entry_points.txt` |
| 构建上下文 = 仓库根，必须有 `.dockerignore` | 否则 `.venv/`、`.uv-cache/`、`.git/`、本地 `.env` 全被送进上下文 | 已加；排除项见 `.dockerignore` |
| Dockerfile 的 `COPY` 引用不存在的文件 = 构建直接失败 | `docker/agent.Dockerfile` 曾引用不存在的 `services/agent/README.md` | 已补该文件；改 Dockerfile 时留意每个 `COPY` 源 |
| 沙箱子进程写不进旧目录 | 子进程用应用容器令牌，靠目录上那条 `S-1-4-*` 能力条目放行；旧目录只带着上一次会话的条目 | 现象与处理见 [operations.md §6](operations.md)；不要手工删 deny、不要递归替换子权限 |

## 7. OCR 的实现级坑（详见 [ocr.md](ocr.md)）

- 同一张图解码两次（HTTP 层转 RGB→PNG，引擎层再转 ndarray），大图 CPU/内存翻倍。
- 429 抢在 413/422 前面：字节/像素校验在并发闸门之后。
- base64 串本身没有长度上限，JSON body 也没上限，真正的闸门在网关/Java 侧。
- `format`/`lang`/`return_bbox` 对真实引擎几乎无效（`return_bbox=false` 只是把 box 置空）。
- 整体置信度是**行均值**，不按字数加权；空文本行被整行丢弃，`lines` 下标与引擎原始输出不再对齐。
- `model` 是硬编码 `pp-ocrv4` 标签，`engineVersion` 是 pip 发行版版本，都不是模型版本。
- 没有任何请求级超时；onnxruntime 线程数未设置；多帧 TIFF 只处理第一帧且静默。
