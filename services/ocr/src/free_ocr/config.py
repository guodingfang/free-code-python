"""服务配置。全部来自环境变量，前缀 ``FREE_OCR_``，大小写不敏感。

配置项都是「部署期常量」，因此用 ``@lru_cache`` 只解析一次；测试里直接
``Settings(...)`` 构造后注入 ``create_app(settings=...)``，不依赖进程环境。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root() -> Path | None:
    """仓库根（含 pyproject.toml 与 services/ 的那一层）；非源码运行时返回 None。"""
    # config.py → free_ocr → src → ocr → services → free-code-python
    here = Path(__file__).resolve()
    parents = here.parents
    if len(parents) <= 4:
        return None
    candidate = parents[4]
    if (candidate / "pyproject.toml").is_file() and (candidate / "services").is_dir():
        return candidate
    return None


def _env_files() -> tuple[Path, ...]:
    """`.env` 候选路径，按优先级从低到高排列（后者覆盖前者）。

    与 free-agent 保持同一套规则：**锚定仓库根**，而不是相对当前工作目录解析。
    默认的 `env_file=".env"` 相对 CWD 解析，从 `services/ocr` 启动就读不到仓库根的
    `.env`，配在里面的 `FREE_OCR_*` 会静默失效（全部回落到默认值）。
    """
    candidates: list[Path] = []
    explicit = os.environ.get("FREE_OCR_ENV_FILE")
    if explicit:
        candidates.append(Path(explicit))
    root = _repo_root()
    if root is not None:
        candidates.append(root / ".env")  # 仓库根：本地开发的主配置
    candidates.append(Path.cwd() / ".env")  # 服务目录：允许就近覆盖
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in candidates:
        resolved = path.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return tuple(unique)


class Settings(BaseSettings):
    """free-ocr 运行配置。密钥（internal_token）只从环境注入，不落仓库。"""

    model_config = SettingsConfigDict(
        env_prefix="FREE_OCR_",
        env_file=_env_files(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 监听端口。8086 是本服务在 compose 内网的固定端口，不与 free-agent(8085) 混用。
    app_port: int = 8086

    # rapidocr | paddleocr | none。none 表示不加载任何模型（/ocr 恒 503）。
    engine: str = "rapidocr"

    # 模型目录（容器内通常是 /models）。空字符串表示用引擎自带的默认模型。
    model_dir: str = ""

    # OCR 语言，缺省中文。请求体里的 lang 优先于这里。
    lang: str = "ch"

    # 同时进行的推理数。超过直接 429，不排队：OCR 单次几百毫秒，排队只会拖垮上游超时。
    max_concurrency: int = 2

    # 图片原始字节上限（10 MiB）。Java 侧已校验，这里是第二道闸门。
    max_image_bytes: int = 10_485_760

    # 解码后像素数上限（宽 × 高），防止「小文件大画布」的解压炸弹。
    max_pixels: int = 40_000_000

    # 非空时，所有 /ocr 请求必须带 X-Internal-Token，且恒定时间比较。
    internal_token: str = ""

    # 日志级别：DEBUG / INFO / WARNING / ERROR。
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    """进程级单例配置。测试可绕过它直接构造 ``Settings``。"""

    return Settings()
