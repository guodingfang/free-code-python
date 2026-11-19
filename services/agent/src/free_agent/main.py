from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from free_agent.agent.conversation_store import conversation_store
from free_agent.agent.quota import run_limiter
from free_agent.agent.store import run_store
from free_agent.api.envelope import AgentApiError
from free_agent.api.health import router as health_router
from free_agent.api.runs import router as runs_router
from free_agent.config import get_settings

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


@app.exception_handler(RequestValidationError)
async def agent_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"code": 1001, "message": "参数校验失败", "data": exc.errors()},
    )


@app.exception_handler(AgentApiError)
async def agent_api_error(_request: Request, exc: AgentApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.code, "message": exc.message, "data": None},
    )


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
