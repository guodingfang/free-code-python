import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from free_agent.agent.conversation_store import conversation_store
from free_agent.agent.quota import run_limiter
from free_agent.agent.store import run_store
from free_agent.api.envelope import AgentApiError, fail_data
from free_agent.api.health import router as health_router
from free_agent.api.runs import router as runs_router
from free_agent.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()
run_store.configure(settings.redis_url)
conversation_store.configure(settings.redis_url)
run_limiter.configure(
    settings.redis_url,
    settings.max_concurrent_runs_per_user,
    settings.run_lock_ttl_seconds,
)

app = FastAPI(
    title="FreeCode Agent",
    version="0.1.0",
    description="Agent orchestration service. Business data and permissions remain in Java services.",
)

# ---------------------------------------------------------------------------
# 平台约定：所有 /api/* 都返回 HTTP 200，业务成败只看 body.code。
#
# 早期这里直接回真实状态码（401/404/422/429），与 Java 服务不一致：
# 前端若有 `if (!response.ok) 当网络异常` 的拦截器，会把「会话不存在」这类
# 正常业务错误显示成网络故障，而且拿不到后端给的 message。
#
# 注意 `AgentApiError.status_code` 仍然保留 —— 它现在只是一个**语义码**，
# 用于日志与测试表达「这是什么类别的错误」，不再驱动响应状态。
# ---------------------------------------------------------------------------
HTTP_OK = 200
SYSTEM_ERROR_CODE = 5000


@app.exception_handler(RequestValidationError)
async def agent_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # jsonable_encoder 不能省：errors() 里的 ctx 可能带 Exception 对象（如 ValueError），
    # 直接塞进 JSONResponse 会在序列化时抛 TypeError，把一个 1001 变成 5000。
    return JSONResponse(
        status_code=HTTP_OK,
        content=fail_data(1001, "参数校验失败", jsonable_encoder(exc.errors())),
    )


@app.exception_handler(AgentApiError)
async def agent_api_error(_request: Request, exc: AgentApiError) -> JSONResponse:
    # 这些是正常业务流（未认证、资源不存在、并发上限），按约定记 info 而不是 error
    logger.info("Agent 业务错误 code=%s http语义=%s message=%s", exc.code, exc.status_code, exc.message)
    return JSONResponse(status_code=HTTP_OK, content=fail_data(exc.code, exc.message))


@app.exception_handler(StarletteHTTPException)
async def agent_http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """框架层错误（路由不存在、方法不支持）也包成信封并回 200。

    映射到平台既有业务码，避免前端为「路径写错」单独做一套处理：
    404 → 1100 不存在；405 / 其它 4xx → 1001 参数失败。
    """
    if exc.status_code == 404:
        code, message = 1100, "接口不存在"
    else:
        code, message = 1001, str(exc.detail) if exc.detail else "请求方式不支持"
    logger.info("Agent 框架层错误 http=%s → code=%s", exc.status_code, code)
    return JSONResponse(status_code=HTTP_OK, content=fail_data(code, message))


@app.exception_handler(Exception)
async def agent_unhandled_error(_request: Request, exc: Exception) -> JSONResponse:
    """未预期异常：回 200 + 5000，与 Java 的 GlobalExceptionHandler 对齐。

    必须 logger.exception 留全栈，否则「恒 200」会让真正的 500 崩溃在监控里静默消失。
    """
    logger.exception("Agent 未处理异常: %s", exc)
    return JSONResponse(status_code=HTTP_OK, content=fail_data(SYSTEM_ERROR_CODE, "服务端异常"))


app.include_router(health_router)
app.include_router(runs_router)


def main() -> None:
    """Run the service using `FREE_AGENT_APP_PORT` as the single source of truth.

    Entry points, in decreasing order of preference:
      * console script `free-agent` (see `[project.scripts]`), used by the Docker image
      * `python -m free_agent.main`
      * `uvicorn free_agent.main:app --port N` for development, where uvicorn's own CLI
        owns the port and this function is bypassed.

    The host stays 0.0.0.0 so the same entry point works inside a container; in
    development prefer the uvicorn CLI with an explicit --host 127.0.0.1.
    """
    import uvicorn

    uvicorn.run("free_agent.main:app", host="0.0.0.0", port=settings.app_port, reload=False)


if __name__ == "__main__":
    main()
