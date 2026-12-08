# free-ocr

FreeCode 知识库的**上游 OCR 推理服务**：把一张图片的字节变成「正文 / 行 / 置信度」。
唯一调用方是 Java 服务 `free-knowledge`（经内网 HTTP），本服务不保存任何状态。

```
Java (free-knowledge) ──POST /ocr(base64)──▶ free-ocr :8086 ──▶ RapidOCR / PaddleOCR
        ▲                                        │
        └───────── text / lines / confidence ─────┘
```

## 职责与边界

**只做**：图片字节 → 文本、行级文本、行级 bbox、置信度。

**不做**（也不应该在这里做）：

| 边界 | 说明 |
| --- | --- |
| 不连数据库 | 没有 DB 连接串，没有 Redis；进程内无持久化 |
| 不写磁盘 | 图片只在内存里解码，模型只在启动时从 `/models` 读入 |
| 不发外部请求 | 无出网调用，无回调；纯内网同步推理 |
| 不感知业务 | 不知道文档、用户、租户、权限；不鉴权业务身份，只做可选的内部令牌校验 |
| 不做表格/版式 | `blocks` 恒为 `[]`，留给将来的结构识别；不做阅读顺序重建与版面还原 |

**日志边界（强约束）**：只记录 `bytes`、`pixels`、`lines`、`conf`、`duration_ms` 与
失败原因类型（`base64_decode` / `image_decode` / `engine_error` …）。
**永不记录图片内容、base64、识别出的文本**。

## 目录结构

```
services/ocr/
├── pyproject.toml            # 包与可选依赖（rapidocr / paddle / dev）
├── README.md
├── src/free_ocr/
│   ├── __init__.py
│   ├── config.py             # pydantic-settings，FREE_OCR_ 前缀
│   ├── schema.py             # HTTP 契约模型（camelCase）
│   ├── errors.py             # ApiError + 错误码
│   ├── engine.py             # OcrEngine 协议 + RapidOCR/PaddleOCR/Null 实现
│   └── main.py               # FastAPI 应用（create_app 支持注入引擎）
├── scripts/
│   ├── make_sample.py        # 生成中文「扫描件风格」样例图（Pillow + 系统字体）
│   └── smoke_ocr.py          # 端到端冒烟：/health → /ocr → 关键词与契约校验
└── tests/
    ├── test_api.py           # TestClient + FakeEngine，覆盖完整契约与错误码
    └── test_engine_stub.py   # 空引擎、工厂降级、bbox 解析
docker/ocr.Dockerfile         # 构建上下文是仓库根
```

### 端到端冒烟（真实模型）

```bash
# 1) 起服务（需已 pip install -e "services/ocr[rapidocr,dev]"）
free-ocr                      # 或 python -m free_ocr.main

# 2) 另开一个终端：自动生成中文样例图并识别
python services/ocr/scripts/smoke_ocr.py

# 也可以指定自己的图片与期望关键词
python services/ocr/scripts/smoke_ocr.py --image scan.png --expect 合约电量 结算电价
```

退出码：`0` 通过、`1` 契约或关键词不满足、`2` 连不上服务或未就绪（`/health` 非 200/未 warmed）。
实测（CPU，RapidOCR pp-ocrv4，917×592 的 9 行中文图）：**2.4s，9 行，置信度 0.992**。

## HTTP 契约

### `POST /ocr`

`Content-Type: application/json`

```json
{
  "image": "<base64>",
  "format": "jpeg|png|bmp|tiff",
  "lang": "ch",
  "return_bbox": true,
  "requestId": "optional"
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `image` | 是 | 图片内容的 base64，允许带 `data:image/...;base64,` 前缀 |
| `format` | 否 | `jpeg` / `png` / `bmp` / `tiff`（`jpg`/`tif` 也接受）；缺省按图片头探测 |
| `lang` | 否 | 识别语言，缺省取 `FREE_OCR_LANG`（默认 `ch`） |
| `return_bbox` | 否 | 默认 `true`；`false` 时 `lines[].box` 一律为空数组 |
| `requestId` | 否 | 只用于排障，服务端不回显 |

成功 `200`：

```json
{
  "engine": "rapidocr",
  "engineVersion": "1.4.0",
  "model": "pp-ocrv4",
  "text": "识别出的正文",
  "confidence": 0.93,
  "lines": [
    { "text": "第一行", "confidence": 0.95, "box": [10, 20, 300, 45] }
  ],
  "blocks": [],
  "durationMs": 812
}
```

* `lines` 一定存在，顺序就是引擎输出顺序（不做阅读顺序重排）。
* `box` 是 `[x1, y1, x2, y2]` 的**整数像素**，原点是图片左上角，满足
  `x2 >= x1`、`y2 >= y1`，负坐标已裁到 0；`return_bbox=false` 时为空数组 `[]`。
* `confidence` 与 `lines[].confidence` 都是 **0–1** 的浮点（不是百分数）。整体置信度是
  各有效行的均值；没有识别出任何行时为 `0.0`。
* `blocks` **恒为空数组**，字段必须保留（将来放表格/结构识别结果）。
* `durationMs` 是本次请求在服务端的耗时（整数毫秒，从进入处理器到序列化前）。

### `GET /health`

就绪（200）：

```json
{ "status": "ok", "engine": "rapidocr", "model": "pp-ocrv4", "warmed": true }
```

未就绪（**503**）：

```json
{
  "status": "warming",
  "engine": "rapidocr",
  "model": "pp-ocrv4",
  "warmed": false,
  "detail": "模型加载中"
}
```

`status`：

| 值 | 含义 |
| --- | --- |
| `ok` | 模型已加载，可以接单（200） |
| `warming` | 启动预热尚未结束（503） |
| `error` | 加载失败、依赖缺失、或 `FREE_OCR_ENGINE=none`（503），`detail` 给出原因 |

### `GET /version`

```json
{ "engine": "rapidocr", "engineVersion": "1.4.0", "model": "pp-ocrv4", "version": "0.1.0" }
```

不依赖引擎就绪状态，恒 200。

### 错误响应

统一结构：`{"code": <int>, "message": "<中文可读>", "detail": "<可选>"}`。

| HTTP | code | 触发条件 | Java 侧建议 |
| --- | --- | --- | --- |
| 401 | 1002 | 配置了 `FREE_OCR_INTERNAL_TOKEN`，但 `X-Internal-Token` 缺失/不匹配 | 配置错误，不要重试 |
| 413 | 1001 | 字节数超过 `FREE_OCR_MAX_IMAGE_BYTES`，或像素数超过 `FREE_OCR_MAX_PIXELS` | 换压缩图/降分辨率，不重试 |
| 422 | 1001 | 请求体非法、字段缺失、base64 解码失败、图片无法识别尺寸 | 数据问题，不重试 |
| 429 | 1200 | 并发位已满（**不排队，立即失败**） | 退避重试或降级 |
| 503 | 1203 | 引擎未就绪（加载中/加载失败/依赖缺失）或推理异常 | **可重试**，按退避轮询 |

> Java 侧自己的 1204 包装可以保留，不必与这里的 1203 一致；但请保留 「503 = 可重试」语义。

## 环境变量

前缀 `FREE_OCR_`，大小写不敏感。`.env` 的候选顺序：`FREE_OCR_ENV_FILE` → 仓库根 `.env` → 当前工作目录
`.env`（后者覆盖前者，与 free-agent 同一套规则；细节见 [docs/ocr.md](../docs/ocr.md)）。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FREE_OCR_APP_PORT` | `8086` | 监听端口（`free-ocr` / `python -m free_ocr.main` 生效） |
| `FREE_OCR_ENGINE` | `rapidocr` | `rapidocr` / `paddleocr` / `none` |
| `FREE_OCR_MODEL_DIR` | `""` | 模型目录，容器内一般是 `/models`；空表示用引擎默认模型 |
| `FREE_OCR_LANG` | `ch` | 默认识别语言，请求体 `lang` 优先 |
| `FREE_OCR_MAX_CONCURRENCY` | `2` | 同时推理数，超过立即 429 |
| `FREE_OCR_MAX_IMAGE_BYTES` | `10485760` | 图片字节上限（10 MiB） |
| `FREE_OCR_MAX_PIXELS` | `40000000` | 解码后像素上限（宽 × 高） |
| `FREE_OCR_INTERNAL_TOKEN` | `""` | 非空时 `/ocr` 必须带 `X-Internal-Token`，恒定时间比较 |
| `FREE_OCR_LOG_LEVEL` | `INFO` | 日志级别 |

## 本地运行

```powershell
# 1) 装依赖（只需要 dev + rapidocr 时；paddle 依赖很大，按需）
& .\.venv\Scripts\python.exe -m pip install -e ".\services\ocr[dev]"
& .\.venv\Scripts\python.exe -m pip install -e ".\services\ocr[rapidocr]"

# 2) 三种启动方式（端口 8086）
& .\.venv\Scripts\python.exe -m pip show free-ocr      # 确认脚本已装
free-ocr                                               # 读 FREE_OCR_APP_PORT
& .\.venv\Scripts\python.exe -m free_ocr.main          # 等价
& .\.venv\Scripts\python.exe -m uvicorn free_ocr.main:app --port 8086
```

> `uvicorn free_ocr.main:app` 这种写法**不读** `FREE_OCR_APP_PORT`，端口由 `--port` 决定；
> 容器和 compose 里统一用 `free-ocr`，端口只在环境变量里配一处。
>
> 没有 `rapidocr` 依赖时服务照样能启动：`/health` 返回 503 `error`，
> `/ocr` 返回 503 `code=1203`，进程不退出。本地只调契约可以设
> `FREE_OCR_ENGINE=none`。

健康检查与版本：

```powershell
curl.exe http://127.0.0.1:8086/health
curl.exe http://127.0.0.1:8086/version
```

### 快速自测 `/ocr`

```powershell
$b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes(".\sample.png"))
$body = @{ image = $b64; format = "png"; lang = "ch"; return_bbox = $true } | ConvertTo-Json
Invoke-RestMethod -Uri http://127.0.0.1:8086/ocr -Method Post -ContentType "application/json" -Body $body
```

## 切换引擎

| 配置 | 行为 |
| --- | --- |
| `FREE_OCR_ENGINE=rapidocr` | 默认。`rapidocr-onnxruntime`，模型 PP-OCRv4，`pip install -e ".\services\ocr[rapidocr]"` |
| `FREE_OCR_ENGINE=paddleocr` | `paddleocr` + `paddlepaddle`，`pip install -e ".\services\ocr[paddle]"`；显存/内存占用明显更大 |
| `FREE_OCR_ENGINE=none` | `NullEngine`，不加载模型，`/ocr` 恒 503 `1203`（契约联调/无模型环境用） |
| 未知值 | 记 WARNING，退化为 `NullEngine` |

引擎切换只改环境变量，HTTP 契约不变。两个真实引擎都在**首次 `warmup()`** 时才
`import`，因此「依赖没装」不会让进程起不来：

* 依赖缺失 → `build_engine` 直接返回 `NullEngine`，`/health` 的 `detail` 会写
  `未安装 rapidocr-onnxruntime`；
* 依赖在但模型加载失败 → 引擎保持 `ready=false`，`/health` 为 `error`，`/ocr` 503。

`warmup()` 由 FastAPI startup 丢到**线程池**里执行，不阻塞事件循环的请求处理；
失败只记状态、记 WARNING，进程不退出（Java 会拿到 503 并按可重试处理）。

## 并发与线程安全

* 推理是同步 CPU 密集调用，统一走线程池（`run_in_threadpool`），不占事件循环。
* 进程内 `threading.BoundedSemaphore(FREE_OCR_MAX_CONCURRENCY)` 做闸门，
  `acquire(blocking=False)` 失败立刻 429，**不排队**（避免把上游超时拖成雪崩）。
* RapidOCR/PaddleOCR 实例不保证线程安全，引擎内部用 `threading.Lock` 串行化推理，
  所以「并发数」实际上是「同时在途的请求数」，不是并行推理数。

## 日志

标准库 `logging`，格式 `时间 级别 logger 消息`。启动行：

```
2026-11-18 15:30:57,920 INFO free_ocr.main free-ocr 启动 engine=rapidocr port=8086 concurrency=2 max_image_bytes=10485760 max_pixels=40000000
```

每次成功请求一行（不含任何图片内容或识别文本）：

```
2026-11-18 15:30:58,731 INFO free_ocr.main OCR 完成 bytes=48213 pixels=640000 lines=12 conf=0.930 duration_ms=812
```

失败打 WARNING，带原因类型：`base64_decode` / `image_decode` / `decompression_bomb` /
`request_validation` / `推理异常（XxxError）` / 引擎依赖缺失。

## 测试

```powershell
& .\.venv\Scripts\python.exe -m pytest services/ocr/tests -q
& .\.venv\Scripts\python.exe -m compileall -q services/ocr
```

* 测试全部用 `FakeEngine` 注入（`create_app(engine=..., settings=...)`），
  **不需要真实模型**，也不需要网络。
* `services/ocr/pyproject.toml` 里配了 `pythonpath = ["src"]`，所以不先
  `pip install -e` 也能在仓库根直接跑；装了包则两者都可用。
* 覆盖：200 契约、`return_bbox=false`、非法 JSON/缺字段/base64 非法（422）、
  字节与像素超限（413）、令牌（401）、引擎未就绪（503 + `/health` warmed=false）、
  并发满载（429）与恢复、多帧 TIFF 取第一帧、4 点坐标 → 外接矩形。

## Docker

构建上下文必须是**仓库根**（镜像要 `services/ocr/src`，而不是根目录的 `app/`）：

```bash
# 在 free-agent 仓库根执行
docker build -f docker/ocr.Dockerfile -t free-ocr:0.1.0 .

docker run --rm -p 127.0.0.1:8086:8086 \
  -e FREE_OCR_ENGINE=rapidocr \
  -v /srv/ocr-models:/models:ro \
  free-ocr:0.1.0
```

* 基础镜像 `python:3.12-slim`；内网请替换镜像源，生产建议 pin digest。
* 非 root（uid 10001）运行，`WORKDIR /app`，`EXPOSE 8086`。
* 镜像内 `pip install -e "/app/services/ocr[rapidocr]"`，`CMD ["free-ocr"]`。
* `HEALTHCHECK` 用标准库打 `GET /health`；模型加载期间返回 503，容器先 `starting`
  再变 `unhealthy`，`start-period=180s` 给模型加载留时间。
* **compose 里不要发布宿主端口**：只让同网络的 `free-knowledge` 通过
  `http://free-ocr:8086` 访问。

## 已知限制

* **单 worker**：信号量与引擎锁都是进程内的，不要 `uvicorn --workers > 1`（会重复加载模型、
  并发放大 N 倍）。要扩容就多开容器副本。
* 不做**表格结构**识别（`blocks` 恒空），不做**版式还原**与**阅读顺序重建**。
* 多帧 TIFF 只处理**第一帧**（不报错，静默忽略后续帧）。
* 不做旋转矫正/去噪等预处理，角度依赖引擎自带的分类器。
* 没有请求级超时：推理是同步的，靠上游（Java/网关）超时兜底。
* 不做结果缓存：相同图片重复请求会重复推理。
* 只支持 `jpeg/png/bmp/tiff`（含 `jpg/tif` 别名），其它格式 422。

## Java 侧对接要点

1. `lines[].box` = `[x1, y1, x2, y2]`，**像素坐标、原点左上、整数**，是引擎四边形框的外接矩形；
   不要当成 `[x, y, w, h]`，也不要再乘缩放比例。
2. `confidence` 与 `lines[].confidence` 都是 **0–1**，可直接乘 100 展示；不是 0–100。
3. `return_bbox=false` 时 `lines[].box` 为 `[]`，前端按行展示文本时用这个模式更省带宽。
4. `503`（code 1203）**可重试**：启动预热、模型加载失败、推理异常都会走这里；
   `429`（code 1200）不要原地重试，要退避或降级。
5. `413`/`422`（都是 code 1001）是数据问题，重试也没用；`401`（code 1002）是配置问题。
6. 只有在 compose 内网才可留空 `FREE_OCR_INTERNAL_TOKEN`；一旦设置，所有 `/ocr` 请求
   必须带 `X-Internal-Token`（建议由网关或 Java 服务端注入，不要下发给浏览器）。
7. `blocks` 字段现在恒为 `[]`，Java 侧按「可能为空数组、将来可能非空」解析，不要写死忽略。
