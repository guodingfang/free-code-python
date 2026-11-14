from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status

from app.agent.models import AgentRun, AgentRunRequest
from app.agent.service import AgentService
from app.clients.java import JavaToolClient
from app.config import Settings, get_settings

router = APIRouter(prefix="/api/agent", tags=["agent"])


def _client(
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> JavaToolClient:
    return JavaToolClient(
        base_url=settings.java_base_url,
        timeout_seconds=settings.java_timeout_seconds,
    )


@router.post("/runs", response_model=AgentRun)
async def create_run(
    request: AgentRunRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008,
) -> AgentRun:
    if not authorization:
        await client.aclose()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    service = AgentService(client)
    try:
        return await service.run(request, authorization)
    finally:
        await client.aclose()


@router.get("/runs/{run_id}", response_model=AgentRun)
def get_run(run_id: str) -> AgentRun:
    run = AgentService.get(run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    return run
