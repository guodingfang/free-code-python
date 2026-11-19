from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Agent service settings. Secrets must come from env, never from repo."""

    model_config = SettingsConfigDict(env_prefix="FREE_AGENT_", env_file=".env", extra="ignore")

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
