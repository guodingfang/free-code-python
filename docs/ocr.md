# free-ocr（8086）实现笔记

**对外契约以 [services/ocr/README.md](../services/ocr/README.md) 为准**（路由、字段、错误码表、环境变量、
引擎切换、启动方式都在那里）。本文是从「要改这份代码」的角度记的实现细节与坑，两者刻意不重复。

## 1. 一次 `/ocr` 请求的处理流水线

顺序很重要，它决定了同一个坏请求会先拿到哪个错误码：

```text
路由依赖 _require_token        → 401 / 1002（FREE_OCR_INTERNAL_TOKEN 非空时才校验）
pydantic 校验请求体            → 422 / 1001
处理器内 engine.ready          → 503 / 1203（预热中 / 加载失败 / 依赖缺失 / none）
threading.BoundedSemaphore.acquire(blocking=False) → 429 / 1200
线程池（run_in_threadpool）里：
  ├─ 去 data: 前缀 + 去空白 → base64(validate=True) → 422 / 1001
  ├─ 解码后字节数 > max_image_bytes → 413 / 1001
  ├─ Pillow 读 header → 宽×高 > max_pixels / DecompressionBomb → 413 / 1001
  ├─ Image.open → convert("RGB") → 内存 PNG（引擎永远拿到 PNG，跟请求里的 format 无关）
  ├─ engine.recognize(...)（引擎内部再持锁，失败包成 503 / 1203）
  └─ 组装 OcrResponse
finally: 释放信号量
```

两个后果值得记住：

- **429 会抢在 413/422 前面**：字节/像素校验在 acquire 之后，并发满时连畸形图片也返回 429。
  想优先报「图太大」，得把校验提到闸门之前（会牺牲一点内存保护）。
- **body 大小本身没有上限**：先 `b64decode` 再判长度，超长 body 触发 413 之前内存就已经分配了。
  真正的第一道闸门在网关/Java 侧。

## 2. 引擎选择与预热

| 引擎 | 何时选 | 预热做什么 |
| --- | --- | --- |
| `RapidOcrEngine` | `FREE_OCR_ENGINE=rapidocr`（默认）且 `find_spec("rapidocr_onnxruntime")` 命中 | 线程池里 `import` + 构造；构造抛 `TypeError` 时**丢弃 model_dir 重试一次** |
| `PaddleOcrEngine` | `FREE_OCR_ENGINE=paddleocr` 且 `find_spec("paddleocr")` 命中 | 依次尝试 3 组 kwargs（全参数 → 去掉 `show_log` → 只留 `lang`+模型目录），只回退 `TypeError` |
| `NullEngine` | 依赖缺失 / `none` / 未知取值 | 只打 WARNING，`ready` 永假，`recognize` 直接抛 `EngineUnavailable` |

要点：

- `build_engine` 只用 `importlib.util.find_spec` **探测**，不真 import，所以缺依赖时进程照常起来。
- 预热在 FastAPI lifespan 里 `asyncio.create_task` + `run_in_threadpool`，不阻塞启动；失败只置
  `state.warmup_error` 并记 WARNING，**进程不退出**（Java 会拿到 503 并按可重试处理）。
- `warmup()` 幂等（持锁 + `if ready: return`），测试与并发启动都安全。
- 关闭时只 `cancel()` 预热协程：**线程里的加载不可中断**，取消只是不再等它。
- `get_settings()` 是 `lru_cache`：改配置必须重启进程。

## 3. 输出解析与聚合

- 统一结构 `OcrLineData(text, confidence, box)` / `OcrResultData(text, confidence, lines, blocks)`。
- 两个解析器都是**防御式**的：RapidOCR 兼容 `(result, elapse)` 元组、带 `txts` 属性的结果对象、dict、
  嵌套 list；Paddle 兼容 `rec_texts/rec_scores/rec_polys` 这类新 dict 形态与 `[box, (text, score)]` 老形态。
  不认识的三元组直接跳过，不抛异常。
- 单行置信度 `_clamp_confidence`：`float()` 失败或 NaN → 0.0，其余夹到 `[0,1]`（1.7 → 1.0）。
- 整体置信度 = **有效行的算术平均**（不按字数加权、不取最小值、不取引擎全局分）。没有有效行时为 0.0。
- **空文本行被整行丢弃**（`text.strip()` 为空 → `None`），所以 `lines` 的下标与引擎原始输出不一一对应。
- `box` = `[x1,y1,x2,y2]`，先四舍五入再裁负到 0，恒满足 `x2>=x1`、`y2>=y1`。
- **不重排阅读顺序**：`lines` 顺序就是引擎输出顺序，没有列切分/按 y 排序。
- `blocks` 恒为 `[]`（字段保留给未来的版面分析）。

## 4. `/health` 与 `/version` 的语义差异

| | `/health` | `/version` |
| --- | --- | --- |
| 状态码 | `ready` 才 200，否则 503 | 恒 200 |
| `status` | `ok` / `warming` / `error` | — |
| `detail` | `warming`→`模型加载中`；`error`→`异常类名: 消息` 或引擎自带 detail；`ok` 时该键**不出现** | — |
| 用途 | 就是 readiness probe（Docker HEALTHCHECK 用它） | 排查「装的到底是哪个引擎版本」 |

不对称之处：`/ocr` 的 503 detail 取自 `engine.detail`，**不读** `state.warmup_error`；所以预热抛异常时
`/health` 的 detail 比 `/ocr` 更详细。`/version` 里的 `engineVersion` 是 pip 发行版版本，不是模型版本；
`model` 是硬编码标签 `pp-ocrv4`，不随 `FREE_OCR_MODEL_DIR` 变化。

## 5. 实现层面的坑

1. **同一张图解码两次**：HTTP 层 `Image.open → convert("RGB") → 内存 PNG`，引擎层再 `Image.open → ndarray`。
   大图 CPU/内存翻倍；这也是「请求里的 format 不参与解码」的原因 —— 引擎拿到的永远是 PNG。
2. **40M 像素的内存量级**：`max_pixels=40_000_000` 的 RGB 约 120 MB，叠加 PNG buffer、ndarray 副本与原始
   字节，单请求峰值数百 MB；`max_concurrency=2` 会叠加。调大上限前先算内存。
3. **`boxes or [...]` 的 numpy 真值歧义**：`parse_rapid_output` 里对「带 `txts` 属性的结果对象」用了
   `boxes or [...]`，如果 `boxes` 是多元素 `ndarray` 会抛 `ValueError: truth value of an array is ambiguous`，
   最终表现为 503「推理异常」。目前不是已知路径，但换 rapidocr 版本时要重新验证。
4. **`lang` / `format` / `return_bbox` 对真实引擎几乎无效**：RapidOCR 构造不接收 `lang`；Paddle 的 `lang`
   来自构造期配置而非请求；`return_bbox=false` 只是 HTTP 层把 `box` 置空，推理照算 bbox。
5. **单 worker 是硬约束**：信号量与引擎锁都是进程内的。`uvicorn --workers 2` 会重复加载模型（内存翻倍）
   且「并发上限」变成 2N。扩容只能加副本。
6. **并发数 ≠ 并行推理数**：引擎内部 `threading.Lock` 串行化推理，第 2 个在途请求会在锁上阻塞
   （时间计入 `durationMs`），第 3 个才 429。
7. **没有任何请求级超时**：代码里没有 `asyncio.wait_for`，慢图只能靠上游/网关超时兜底。
8. **onnxruntime 线程数未设置**：没有 `intra_op_num_threads` / `OMP_NUM_THREADS`，吃引擎默认值。
9. **多帧 TIFF 只处理第一帧且静默**：`Image.open` 默认停在首帧，不 `seek`、不提示。
10. **`import free_ocr.main` 有副作用**：模块级 `app = create_app()` 会解析配置、构造引擎、`basicConfig`。
    测试虽然自己造 `Settings`，但模块级 app 已经按宿主环境建过一次。
11. **兜底捕获不全**：只把 `ApiError` / `RequestValidationError` 转成契约错误体；解码阶段的 `MemoryError`
    等会走 FastAPI 默认 500（不在契约表内）。
12. **配置里没有数值约束**：`Settings` 无 `ge=`，`max_concurrency<=0` 会被 `max(1, …)` 夹到 1，
    但启动日志打印的是原始值，两者可能不一致。

## 6. 测试

- `services/ocr/tests/test_api.py`：`TestClient(create_app(engine=FakeEngine(), settings=Settings(...)))`，
  显式传全部字段并 `_env_file=None`，不读 `.env`、不受宿主环境影响；图片由 Pillow 现场生成。
  覆盖 200 全字段、`return_bbox=false`、data URL、多帧 TIFF、422/413/401/429/503 各条路径。
- `services/ocr/tests/test_engine_stub.py`：不碰 HTTP 也不碰模型。按 `find_spec` 结果**条件断言**
  （装了引擎就断言真实类型，没装就断言 `NullEngine`），所以两种环境都能跑；用 `monkeypatch` 伪造
  `__import__` 抛 `ImportError` 验证「缺依赖不崩」。
- `services/ocr/tests/test_ocr_config_env.py`：`.env` 锚定仓库根（见第 7 节），不随 CWD 漂移。
- **未覆盖**：预热抛异常后 `/health` 的 `error` 分支、Paddle 的整个预热/回退路径、RapidOCR 成功加载路径、
  真实并发（用预占信号量模拟，没有压测线程池与锁）。

## 7. `.env` 的定位规则（与 free-agent 对齐）

`config.py::_env_files()` 依次尝试，后出现的覆盖前面的：

```text
FREE_OCR_ENV_FILE  →  仓库根/.env  →  cwd/.env
```

早先是 pydantic 默认的 `env_file=".env"`，**相对当前工作目录**解析：从 `services/ocr` 启动就读不到
仓库根的 `.env`，配在里面的 `FREE_OCR_*`（引擎、令牌、上限）会静默失效、全部回落默认值。
现在锚定仓库根，起服务的位置不再影响配置，`FREE_OCR_ENV_FILE` 仍可显式指定。
回归用例是 `tests/test_ocr_config_env.py`。

> 注意根 `.env` 是**两个服务共用的**：`FREE_AGENT_*` 与 `FREE_OCR_*` 互不干扰（各自前缀），
> 但同一个文件里既有 Agent 的 Redis、也有 OCR 的引擎配置，改之前先看清前缀。

