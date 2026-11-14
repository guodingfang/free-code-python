from fastapi import FastAPI

from app.api.health import router as health_router
from app.config import get_settings

settings = get_settings()

app = FastAPI(
    title="FreeCode Agent",
    version="0.1.0",
    description="Agent orchestration service. Business data and permissions remain in Java services.",
)

app.include_router(health_router)


def main() -> None:
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.app_port, reload=False)


if __name__ == "__main__":
    main()
