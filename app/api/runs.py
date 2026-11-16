import asyncio
import base64
import json
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sse_starlette.sse import EventSourceResponse

from app.agent.approve import AgentApproveRequest
from app.agent.models import AgentRun, AgentRunListRequest, AgentRunRequest
from app.agent.publish import AgentPublishRequest
from app.agent.registry import run_registry
from app.agent.service import AgentService
from app.clients.java import JavaToolClient
from app.clients.llm import LlmClient
from app.config import Settings, get_settings

router = APIRouter(prefix="/api/agent", tags=["agent"])


def _client(
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> JavaToolClient:
    return JavaToolClient(
        base_url=settings.java_base_url,
        timeout_seconds=settings.java_timeout_seconds,
    )


def _llm(settings: Settings = Depends(get_settings)) -> LlmClient:  # noqa: B008
    return LlmClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        timeout_seconds=settings.llm_timeout_seconds,
    )


def _user_id(authorization: str) -> str:
    """Decode the already-gateway-verified JWT subject for history ownership."""
    try:
        token = authorization.removeprefix("Bearer ").strip()
        payload = token.split(".")[1]
        padding = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + padding))
        return str(data.get("sub") or data.get("username") or "")
    except Exception:  # noqa: BLE001 - invalid token will still be rejected by Java
        return ""


async def _owned_run(run_id: str, user_id: str) -> AgentRun:
    run = await AgentService.get(run_id)
    if run is None or (user_id and run.user_id != user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    return run


@router.post("/runs", response_model=AgentRun)
async def create_run(
    request: AgentRunRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
    llm: LlmClient = Depends(_llm),  # noqa: B008
) -> AgentRun:
    if not authorization:
        await client.aclose()
        await llm.aclose()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    service = AgentService(client, llm)
    try:
        return await service.run(request, authorization, user_id=_user_id(authorization))
    finally:
        await client.aclose()
        await llm.aclose()


@router.post("/runs/list")
async def list_runs(
    request: AgentRunListRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    user_id = _user_id(authorization)
    runs, total = await AgentService.list(
        user_id, request.page, request.page_size, request.status
    )
    return {
        "list": [run.model_dump() for run in runs],
        "total": total,
        "page": request.page,
        "pageSize": request.page_size,
    }


@router.get("/runs/{run_id}", response_model=AgentRun)
async def get_run(
    run_id: str,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> AgentRun:
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    return await _owned_run(run_id, _user_id(authorization))


@router.post("/runs/{run_id}/approve", response_model=AgentRun)
async def approve_run(
    run_id: str,
    request: AgentApproveRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
) -> AgentRun:
    if not authorization:
        await client.aclose()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    try:
        return await AgentService(client).approve(
            run_id, request, authorization, user_id=_user_id(authorization)
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    finally:
        await client.aclose()


@router.post("/runs/{run_id}/publish", response_model=AgentRun)
async def publish_run(
    run_id: str,
    request: AgentPublishRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
) -> AgentRun:
    if not authorization:
        await client.aclose()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    try:
        return await AgentService(client).publish(
            run_id, request, authorization, user_id=_user_id(authorization)
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    finally:
        await client.aclose()


@router.post("/runs/{run_id}/cancel", response_model=AgentRun)
async def cancel_run(
    run_id: str,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> AgentRun:
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")
    run = await _owned_run(run_id, _user_id(authorization))
    task = run_registry.cancel(run_id)
    if task is None:
        if run.status == "cancelled":
            return run
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="没有可取消的运行中任务",
        )
    try:
        await asyncio.wait_for(task, timeout=2)
    except (TimeoutError, asyncio.CancelledError):
        pass
    return await AgentService.get(run_id) or run


@router.post("/stream")
async def stream_run(
    request: AgentRunRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
    llm: LlmClient = Depends(_llm),  # noqa: B008
) -> EventSourceResponse:
    if not authorization:
        await client.aclose()
        await llm.aclose()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization")

    run_id = str(uuid.uuid4())

    async def events() -> AsyncIterator[dict[str, str]]:
        task = asyncio.current_task()
        if task is not None:
            run_registry.register(run_id, task)
        try:
            yield {
                "event": "run.started",
                "data": json.dumps({"runId": run_id, "goal": request.goal}),
            }
            sent = 0
            last: AgentRun | None = None
            async for run in AgentService(client, llm).stream(
                request, authorization, run_id=run_id, user_id=_user_id(authorization)
            ):
                for step in run.steps[sent:]:
                    yield {
                        "event": "step.completed",
                        "data": json.dumps(step.model_dump(), ensure_ascii=False),
                    }
                sent = len(run.steps)
                last = run
            if last is None:
                raise RuntimeError("Agent 没有返回运行状态")
            event = "run.completed" if last.status == "succeeded" else "run.failed"
            yield {"event": event, "data": json.dumps(last.model_dump(), ensure_ascii=False)}
        finally:
            run_registry.unregister(run_id)
            await client.aclose()
            await llm.aclose()

    return EventSourceResponse(events())
