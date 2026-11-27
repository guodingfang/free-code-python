import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root() -> Path | None:
    """仓库根（含 pyproject.toml 与 services/ 的那一层）；非源码运行时返回 None。"""
    # config.py → free_agent → src → agent → services → free-code-python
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

    默认的 `env_file=".env"` 是相对**当前工作目录**解析的：从 `services/agent`
    启动时读不到仓库根的 `.env`，`java_base_url` 会静默回落到
    `http://free-gateway:8080`（Docker 服务名），在宿主机上必然
    `getaddrinfo failed`。这里把仓库根锚定为候选，工作目录不再影响结果。
    """
    candidates: list[Path] = []
    explicit = os.environ.get("FREE_AGENT_ENV_FILE")
    if explicit:
        candidates.append(Path(explicit))
    root = _repo_root()
    if root is not None:
        candidates.append(root / ".env")  # 仓库根：本地开发的主配置
    candidates.append(Path.cwd() / ".env")  # 服务目录：允许就近覆盖
    # 去重但保持顺序
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in candidates:
        resolved = path.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return tuple(unique)


class Settings(BaseSettings):
    """Agent service settings. Secrets must come from env, never from repo."""

    model_config = SettingsConfigDict(
        env_prefix="FREE_AGENT_",
        env_file=_env_files(),
        extra="ignore",
    )

    app_name: str = "free-agent"
    app_port: int = 8085

    # Java gateway/tool API. Python never connects to business databases.
    # The caller's Authorization header is always forwarded; self-reported user
    # ids are never trusted.
    java_base_url: str = "http://free-gateway:8080"
    java_timeout_seconds: float = 30.0

    # Identity comes from free-gateway's X-User-Id header, which the gateway strips
    # from inbound requests and re-injects after verifying the JWT. Set this to true
    # only for local debugging straight against 8085: it falls back to decoding the
    # Authorization subject WITHOUT signature verification.
    allow_decoded_jwt_fallback: bool = False

    # Optional OpenAI-compatible router. Empty config disables LLM routing.
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 30.0
    redis_url: str = ""

    # 单用户同时进行的 Agent 任务上限。必须与 free-ai 的 ai.limits.max-streams-per-user
    # 保持一致：本层放过的 run 会去调 free-ai 的生成接口，那边超限同样会失败。
    max_concurrent_runs_per_user: int = 3
    # 并发位 TTL。run 每推进一步就续期一次，只需覆盖单步最长耗时（generate 240s）；
    # 进程崩溃后由 TTL 自动回收，不会永久占住名额。
    run_lock_ttl_seconds: int = 900


@lru_cache
def get_settings() -> Settings:
    return Settings()
