# 开发、测试与排障

## 1. 环境

| 项 | 值 / 说明 |
| --- | --- |
| Python | **3.12**。`free-agent` 3.11+ 即可，但 `free-ocr` 的 `rapidocr-onnxruntime` 要求 < 3.13，统一 3.12 最省心 |
| 虚拟环境 | 仓库根 `.venv/`（已 gitignore）。`free-ocr` 与 `free-agent` 共用这一个 venv |
| 依赖安装 | 每个服务各自 `pip install -e`，**根目录不能 `pip install -e .`**（根 `pyproject.toml` 没有 `[project]`） |
| 包管理 | 没有锁文件（`uv.lock` / `requirements.txt` 都没有），依赖只有 `>=x,<y` 区间 → 不同时间装出来的版本会不同 |

```powershell
# 首次
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e "services/agent[dev]"
pip install -e "services/ocr[dev,rapidocr]"   # rapidocr 可选；只调契约可以设 FREE_OCR_ENGINE=none

# 受限环境（pip 解析极慢、build isolation 失败）可改用 uv：
$env:UV_CACHE_DIR = "$(Get-Location)\.uv-cache"    # 默认缓存目录在受限环境下不可写
uv pip install --no-build-isolation -e "services/ocr[dev,rapidocr]"
```

## 2. 跑起来

```powershell
free-agent                                  # 读 FREE_AGENT_APP_PORT，默认 8085
python -m free_agent.main                   # 等价
uvicorn free_agent.main:app --reload --port 8085   # 开发期；端口由 CLI 决定，不吃上面的变量

free-ocr                                    # 读 FREE_OCR_APP_PORT，默认 8086
python -m free_ocr.main
uvicorn free_ocr.main:app --port 8086

# 守护模式（崩溃自动重启、3 秒间隔、无退避、无次数上限）
.\scripts\run-agent.ps1              # 读 $root\.venv\Scripts\python.exe，硬编码
.\scripts\run-agent.ps1 -NoRestart   # 只跑一次
```

> `.ps1` 含中文时必须存成 **UTF-8 with BOM**：PowerShell 5.1 读无 BOM 脚本会按 GBK 解码，
> 中文注释变乱码甚至语法错误。`scripts/run-agent.ps1` 就是带 BOM 的，别用格式化工具去掉。

健康检查：

```powershell
curl.exe http://127.0.0.1:8085/health   # {"status":"ok","service":"free-agent"}，恒 200
curl.exe http://127.0.0.1:8086/health   # 引擎没就绪时 503 + warmed=false + detail
```

## 3. 质量门禁（当前全部绿）

```powershell
.\.venv\Scripts\python.exe -m pytest -q          # 109 passed（agent 82 + ocr 27）
.\.venv\Scripts\python.exe -m ruff check .       # All checks passed
.\.venv\Scripts\python.exe -m mypy               # Success: no issues found in 29 source files
```

配置分布：

| 项 | 位置 | 现状 |
| --- | --- | --- |
| pytest | 根 `pyproject.toml`（`testpaths` / `pythonpath` / `asyncio_mode=auto`）+ `services/ocr/pyproject.toml`（自己的 `testpaths`） | 根目录一次跑两个服务；`pythonpath` 让不装包也能 import |
| ruff | 根：`line-length=100`、`target-version=py311`、`known-first-party=["free_agent","free_ocr"]`；`services/ocr`：自己一份（`py312`） | `ruff check` 绿 |
| mypy | 根：`strict=true`、`files=[...]`、`mypy_path`、`plugins=["pydantic.mypy"]`、对两个 OCR 引擎 `ignore_missing_imports` | `mypy` 绿（29 文件） |
| ruff format | 无 `[tool.ruff.format]` | **未纳入门禁**：`ruff format --check .` 会报 25 个文件。历史排版是手工的，别在无关改动里顺手全量格式化（diff 会淹没有效改动） |

关于 ruff 的两个坑：

- `known-first-party` 不能省：ruff 只从仓库根看，猜不到 `services/*/src` 下的 `free_agent` / `free_ocr` 是本仓包，
  会认为 `from free_agent…` 与 `import pytest` 同组，进而要求删掉中间那个语义正确的空行。
- `services/ocr/pyproject.toml` 有独立的 `[tool.ruff]`，所以 OCR 代码按 `py312` 检查、agent 按 `py311`，
  同一仓库两个目标版本。要统一的话删掉 OCR 那份配置即可（本仓实际统一用 3.12）。

pytest 的两个坑：

- **两个服务不能有同名测试文件**。测试目录没有 `__init__.py`，pytest 默认 `prepend` 导入模式，
  同名模块会撞车（`import file mismatch`）。`test_config_env.py` 已经因此改名成
  `services/ocr/tests/test_ocr_config_env.py`。新增测试前先看一眼对面的文件名。
- **测试会读到根 `.env`**：`free_agent.main` 在 import 时就按 `.env` 配置了 `run_store` /
  `conversation_store` / `run_limiter`。本机 Redis 起着时，跑测试可能往真实 `free-agent:*` 键里写东西。
  会话相关测试用 autouse fixture 把 `_redis` 置空自救；`run_store` / `run_limiter` 还没有这层保护。
  想彻底隔离就给测试加 `FREE_AGENT_REDIS_URL=`（或 `_env_file=None`）。

## 4. Docker

构建上下文**都是仓库根**（`COPY services/<svc>/…` 需要），每个服务一个 Dockerfile：

```powershell
docker build -f docker/agent.Dockerfile -t free-code-python/agent .
docker build -f docker/ocr.Dockerfile   -t free-code-python/ocr   .
```

| | agent | ocr |
| --- | --- | --- |
| 基础镜像 | `python:3.12-slim` | 同 |
| 安装 | `pip install /app/services/agent`（非 editable，不带 dev） | `pip install -e "/app/services/ocr[rapidocr]"` |
| 非 root | ❌ 以 root 运行 | ✅ uid/gid 10001 |
| HEALTHCHECK | ❌ 无 | ✅ `urllib` 打 `/health`，`start-period=180s`（等模型加载） |
| 遗留 | `COPY` 里引用了 `services/agent/README.md`（曾缺失导致构建直接失败，现已补上这个文件） | — |

已知限制与注意点：

- **内网 `docker.io/python:3.12-slim` 可能 403**：换可用 registry，并建议 pin digest。
- `.dockerignore` 已加上（排除 `.venv/`、`.uv-cache/`、`.git/`、`.env` 等）—— 之前没有它，构建上下文会把
  数百 MB 的虚拟环境与本地 `.env` 一起发出去。
- agent 的 `/health` 只返回进程存活，不探 Redis / Java，所以即使加 HEALTHCHECK 也测不到真实依赖。
- `--workers > 1` 对 `free-ocr` 是**错的**：并发位与引擎锁都是进程内的，多 worker 会重复加载模型。
  agent 的配额在 Redis，可以多副本。
- 没有锁文件 → 同一 Dockerfile 不同时间构建得到的依赖版本可能不同。

## 5. 联调脚本

全部从环境变量取凭据（`FREE_AGENT_BASE_URL` 默认 `http://127.0.0.1:8080`、`FREE_AGENT_TEST_USER`、
`FREE_AGENT_TEST_PASSWORD`、可选 `FREE_AGENT_TEST_PAGE_ID`），**不要把用户名密码写进脚本**。

| 脚本 | 用途 |
| --- | --- |
| `scripts/smoke_stack.py` | 全栈冒烟：登录 → 一次短 run → 打印 status / kind / steps / answer，最常用的「通不通」判定 |
| `scripts/probe_stream.py` | 直连 8085 探测 SSE：耗时、字节数、事件序列、尾部内容 —— 用来区分「超时」还是「解析出错」 |
| `scripts/check_stream_ping.py` | 验证心跳：统计 40 秒内的 ping 与间隔，输出 `PING_OK` |
| `scripts/check_stream_abort.py` | 拿到 runId 后主动断流，回查 run 是否收敛为 `cancelled` |
| `scripts/check_history_readable.py` | 验证会话历史自带摘要（`kind/summary/run_status`），不需要逐条回查 run |
| `scripts/schema_depth.py` | 统计最近 40 条 run 的页面层级深度，发现「一切扁平」的退化 |
| `scripts/compare_agent_vs_legacy.py` | Agent vs 旧 AI 的 10 条用例对比，产出 Markdown + JSON（会自建并删除临时页面） |
| `scripts/migrate_summary_field.py` | 一次性迁移 `summary.elementCount → topLevelElementCount`，默认 dry-run，`--apply` 落盘 |
| `services/ocr/scripts/smoke_ocr.py` | OCR 端到端冒烟：要求 `/health` 已 warmed，再识别并校验关键词/置信度，退出码 0/1/2 |
| `services/ocr/scripts/make_sample.py` | 生成「扫描件风格」中文样例图（旋转 + 模糊 + 噪点），离线可跑 |

历史评测结果在 [docs/eval/](eval/)：`compare-report-2.md` / `.json`（改造后 10 条用例的耗时、元素数、校验结果对比）。

## 6. 排障清单

| 现象 | 先查什么 |
| --- | --- |
| 启动就 `getaddrinfo failed` / `Name or service not known` | `.env` 没被加载，`java_base_url` 用了默认的 Docker 服务名。宿主机要 `FREE_AGENT_JAVA_BASE_URL=http://127.0.0.1:8080`；确认从哪个目录启动、`FREE_AGENT_ENV_FILE` 有没有指错 |
| Windows 上 `bind` 报 `WinError 10013 以访问权限不允许的方式访问套接字` | 不是权限问题，是**端口已被占用**：uvicorn 先 `SO_REUSEADDR` 再 bind，Windows 在地址已被监听时返回 `WSAEACCES` 而不是 `WSAEADDRINUSE`。先 `netstat -ano \| findstr :8085` |
| 接口「没有任何报错」但业务没成功 | 这是设计：`/api/*` 恒返回 HTTP 200，成败看 `body.code`。看日志里的 `Agent 业务错误 code=…` |
| SSE 长时间没有输出 | 有 15 秒 `ping`；若连 ping 都没有，是链路/代理缓冲问题，用 `probe_stream.py` 定位 |
| run 一直 `running`，前端无限转圈 | 进程崩过。`GET /runs/{id}` 会在 10 分钟后把它对账成 `failed`（「运行中断」）；想立刻恢复就重发一条 |
| 并发上限报 1200 但明明没有在跑的 | Redis 里 `free-agent:lock:run:{userId}` 有未回收的槽位（TTL 900 秒自动回收）；或当前是「进程内兜底」而实际部署了多副本 |
| 会话列表顺序/内容在不同副本上不一致 | 没配 `FREE_AGENT_REDIS_URL`，状态退化成进程内字典 |
| `mvn`/`pip` 装依赖极慢或 build isolation 失败 | 受限网络：用 uv + aliyun 镜像 + `--no-build-isolation`，并把 `UV_CACHE_DIR` 指到仓库内 |
| `ruff check --fix` / 子进程写文件报 `E902 拒绝访问` / `PermissionError`，但同一个文件用 PowerShell 能写 | 当前会话的沙箱子进程没有继承到该目录的写权限（旧目录只有上一次会话的授权）。换新目录、用编辑器/工具链自带的写能力，或按下面「权限」一节处理 |

### 权限：子进程写不进 `services/**`

症状固定：`python` / `ruff` 这类**子进程**对 `services/agent/src`、`services/agent/tests` 下的文件写失败
（`E902`、`PermissionError`），而同一个文件在 PowerShell 里 `Set-Content` / `[IO.File]::WriteAllText` 正常，
且 `Get-Acl` 显示当前用户有 `Modify`。原因是沙箱给子进程发的是**应用容器令牌**，靠目录上那条
`S-1-4-*` 能力 ACE 放行；这些目录只带着上一次会话的能力 SID。

判断与处理：

```powershell
# 看目录上到底挂了哪些能力条目（父目录 vs 子目录）
(Get-Acl .).Access | ForEach-Object { $_.IdentityReference.Value }
(Get-Acl services\agent\src).Access | ForEach-Object { $_.IdentityReference.Value }
```

- 差别只在「少了一条 `S-1-4-…`」时，用一次带完全权限的会话补齐权限，或新建目录（新目录会继承当前会话的授权）。
- **不要**手工删 `Everyone` 的 deny 条目、不要递归替换子项权限 —— 会破坏继承链。
- 这不影响你在 IDE 里正常开发；只影响被沙箱拉起的子进程（agent 跑 `ruff --fix`、`pytest` 写缓存等）。

## 7. 常用文件位置

| 内容 | 路径 |
| --- | --- |
| 运行配置 | 仓库根 `.env`（gitignore）；模板 `.env.example`（含两个服务的全部变量） |
| 评测产物 | `docs/eval/` |
| 本地联调残留 | `.agent-eval/`（gitignore，可直接删） |
| 依赖缓存 | `.uv-cache/`（gitignore；受限环境下 uv 缓存只能放仓库内，约 340 MB，删了下次装依赖要重下） |
