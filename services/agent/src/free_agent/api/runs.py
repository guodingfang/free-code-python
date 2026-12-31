import asyncio
import base64
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, status
from sse_starlette.event import ServerSentEvent
from sse_starlette.sse import EventSourceResponse

from free_agent.agent.approve import AgentApproveRequest
from free_agent.agent.models import (
    AgentConversationArchiveRequest,
    AgentConversationCreateRequest,
    AgentConversationDeleteRequest,
    AgentConversationGroupCreateRequest,
    AgentConversationGroupDeleteRequest,
    AgentConversationGroupReorderRequest,
    AgentConversationGroupUpdateRequest,
    AgentConversationListRequest,
    AgentConversationMoveRequest,
    AgentConversationRenameRequest,
    AgentRun,
    AgentRunListRequest,
    AgentRunRequest,
)
from free_agent.agent.progress import progress_scope
from free_agent.agent.publish import AgentPublishRequest
from free_agent.agent.quota import run_limiter
from free_agent.agent.registry import run_registry
from free_agent.agent.service import AgentService
from free_agent.api.envelope import AgentApiError, fail_data, ok
from free_agent.clients.java import JavaToolClient, JavaToolError
from free_agent.clients.llm import LlmClient
from free_agent.config import Settings, get_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent", tags=["agent"])

PING_INTERVAL_SECONDS = 15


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


def _decoded_subject(authorization: str) -> str:
    """Read the JWT subject WITHOUT verifying the signature.

    Only usable as a local-debug fallback: free-gateway is the single authority
    that verifies tokens and then injects X-User-Id.
    """
    try:
        token = authorization.removeprefix("Bearer ").strip()
        payload = token.split(".")[1]
        padding = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + padding))
        return str(data.get("sub") or data.get("username") or "")
    except Exception:  # noqa: BLE001 - malformed token yields no identity
        return ""


def _require_user_id(x_user_id: str | None, authorization: str | None) -> str:
    """Resolve the caller identity the same way the Java services do.

    X-User-Id is injected by free-gateway after it strips any client-supplied
    value, so it is the only trusted source. Decoding Authorization is a
    development-only fallback and must stay off in deployed environments.
    """
    if x_user_id:
        return x_user_id.strip()
    if authorization and get_settings().allow_decoded_jwt_fallback:
        subject = _decoded_subject(authorization)
        if subject:
            return subject
    raise AgentApiError(
        status.HTTP_401_UNAUTHORIZED, 1002, "无法识别用户身份，请重新登录"
    )


async def _owned_run(run_id: str, user_id: str) -> AgentRun:
    if not user_id:
        raise AgentApiError(
            status.HTTP_401_UNAUTHORIZED, 1002, "无法识别用户身份，请重新登录"
        )
    run = await AgentService.get(run_id)
    if run is None or run.user_id != user_id:
        raise AgentApiError(status.HTTP_404_NOT_FOUND, 1100, "运行记录不存在")
    return run


def _sse_data(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _summary_run(run: AgentRun) -> dict[str, Any]:
    """Trim a run for list responses: keep the stable contract, drop heavy artifacts."""
    data = run.model_dump()
    result = data.get("result")
    if isinstance(result, dict):
        agent = result.get("agent")
        if isinstance(agent, dict):
            data["result"] = {
                "agent": {
                    "kind": agent.get("kind"),
                    "summary": agent.get("summary") or {},
                }
            }
        else:
            # Runs created before the agent contract have no structured result.
            data["result"] = None
    return data


@router.post("/conversations")
async def create_conversation(
    request: AgentConversationCreateRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
) -> dict[str, Any]:
    if not authorization:
        await client.aclose()
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        conversation = await AgentService(client).create_conversation(
            _require_user_id(x_user_id, authorization), request.title, request.page_id
        )
        return ok(conversation.model_dump())
    finally:
        await client.aclose()


@router.post("/conversations/list")
async def list_conversations(
    request: AgentConversationListRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    rows, total = await AgentService.list_conversations(
        _require_user_id(x_user_id, authorization),
        request.page,
        request.page_size,
        group_id=request.group_id,
        include_archived=request.include_archived,
    )
    return ok(
        {
            "list": [row.model_dump() for row in rows],
            "total": total,
            "page": request.page,
            "pageSize": request.page_size,
        }
    )


def _conversation_error(exc: LookupError) -> AgentApiError:
    """不存在与越权使用同一句话：不让调用方据此枚举别人的会话/分组 id。

    这里刻意**不**透传 ``str(exc)``：内部的 LookupError 分
    ``conversation not found`` / ``group not found`` 两种，透传会泄露
    「这个 id 是会话还是分组、到底存不存在」，正是上面要防的枚举。
    同时统一成中文，避免英文文案直接弹到中文界面上。
    """
    logger.debug("Agent 资源查找失败: %s", exc)
    return AgentApiError(status.HTTP_404_NOT_FOUND, 1100, "会话或分组不存在，或无权访问")


def _bad_request(exc: ValueError) -> AgentApiError:
    return AgentApiError(status.HTTP_400_BAD_REQUEST, 1001, str(exc))


@router.post("/conversations/rename")
async def rename_conversation(
    request: AgentConversationRenameRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        updated = await AgentService.rename_conversation(
            request.id, _require_user_id(x_user_id, authorization), request.title
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    return ok(updated.model_dump())


@router.post("/conversations/archive")
async def archive_conversation(
    request: AgentConversationArchiveRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        updated = await AgentService.archive_conversation(
            request.id, _require_user_id(x_user_id, authorization), request.archived
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    return ok(updated.model_dump())


@router.post("/conversations/move")
async def move_conversation(
    request: AgentConversationMoveRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        updated = await AgentService.move_conversation(
            request.id, _require_user_id(x_user_id, authorization), request.group_id
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    return ok(updated.model_dump())


@router.post("/conversations/delete")
async def delete_conversation(
    request: AgentConversationDeleteRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        deleted = await AgentService.delete_conversation(
            request.id, _require_user_id(x_user_id, authorization)
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    return ok({"id": deleted.id, "deleted": True})


# ---------------------------------------------------------------- 会话分组
#
# 路由前缀刻意用 /conversation-groups 而不是 /conversations/groups：
# 后者会与 GET /conversations/{conversation_id} 的路径变量产生歧义。


@router.post("/conversation-groups/create")
async def create_conversation_group(
    request: AgentConversationGroupCreateRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        group = await AgentService.create_group(
            _require_user_id(x_user_id, authorization), request.name
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return ok(group.model_dump())


@router.post("/conversation-groups/list")
async def list_conversation_groups(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    groups = await AgentService.list_groups(_require_user_id(x_user_id, authorization))
    return ok({"list": [group.model_dump() for group in groups], "total": len(groups)})


@router.post("/conversation-groups/update")
async def update_conversation_group(
    request: AgentConversationGroupUpdateRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        group = await AgentService.rename_group(
            request.id, _require_user_id(x_user_id, authorization), request.name
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return ok(group.model_dump())


@router.post("/conversation-groups/reorder")
async def reorder_conversation_groups(
    request: AgentConversationGroupReorderRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        groups = await AgentService.reorder_groups(
            _require_user_id(x_user_id, authorization), request.ids
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    return ok({"list": [group.model_dump() for group in groups], "total": len(groups)})


@router.post("/conversation-groups/delete")
async def delete_conversation_group(
    request: AgentConversationGroupDeleteRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        moved, _ = await AgentService.delete_group(
            request.id, _require_user_id(x_user_id, authorization)
        )
    except LookupError as exc:
        raise _conversation_error(exc) from exc
    return ok({"id": request.id, "deleted": True, "movedConversationIds": [c.id for c in moved]})


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        detail = await AgentService.get_conversation(
            conversation_id, _require_user_id(x_user_id, authorization)
        )
        # by_alias：messages[].images 里的 imageId / expiresAt 要与 free-ai 的
        # AiImageVO 保持一致（前端复用同一个 TS 类型）。其余字段没有
        # serialization_alias，输出不受影响。
        return ok(detail.model_dump(by_alias=True))
    except LookupError as exc:
        raise AgentApiError(status.HTTP_404_NOT_FOUND, 1100, str(exc)) from exc


@router.post("/runs")
async def create_run(
    request: AgentRunRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
    llm: LlmClient = Depends(_llm),  # noqa: B008
) -> dict[str, Any]:
    if not authorization:
        await client.aclose()
        await llm.aclose()
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        user_id = _require_user_id(x_user_id, authorization)
        # 并发闸门放在建 run 之前：超限直接 429，不留下一条注定失败的 run 记录
        slot = await run_limiter.acquire(user_id)
    except Exception:
        await client.aclose()
        await llm.aclose()
        raise
    service = AgentService(client, llm)
    try:
        run = await service.run(request, authorization, user_id=user_id)
        return ok(run.model_dump())
    finally:
        await run_limiter.release(slot)
        await client.aclose()
        await llm.aclose()


@router.post("/runs/list")
async def list_runs(
    request: AgentRunListRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    runs, total = await AgentService.list(
        _require_user_id(x_user_id, authorization), request.page, request.page_size, request.status
    )
    return ok(
        {
            "list": [_summary_run(run) for run in runs],
            "total": total,
            "page": request.page,
            "pageSize": request.page_size,
        }
    )


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    run = await _owned_run(run_id, _require_user_id(x_user_id, authorization))
    return ok(run.model_dump())


@router.post("/runs/{run_id}/approve")
async def approve_run(
    run_id: str,
    request: AgentApproveRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
) -> dict[str, Any]:
    if not authorization:
        await client.aclose()
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        run = await AgentService(client).approve(
            run_id, request, authorization, user_id=_require_user_id(x_user_id, authorization)
        )
        return ok(run.model_dump())
    except LookupError as exc:
        raise AgentApiError(status.HTTP_404_NOT_FOUND, 1100, str(exc)) from exc
    except JavaToolError as exc:
        # 透传 Java 业务码（1004 无权限 / 1003 权限快照未同步等），
        # 不能被兜底处理器统一吞成 5000。
        raise AgentApiError(status.HTTP_403_FORBIDDEN, exc.code, exc.message) from exc
    except ValueError as exc:
        raise AgentApiError(status.HTTP_400_BAD_REQUEST, 1200, str(exc)) from exc
    finally:
        await client.aclose()


@router.post("/runs/{run_id}/publish")
async def publish_run(
    run_id: str,
    request: AgentPublishRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
) -> dict[str, Any]:
    if not authorization:
        await client.aclose()
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    try:
        run = await AgentService(client).publish(
            run_id, request, authorization, user_id=_require_user_id(x_user_id, authorization)
        )
        return ok(run.model_dump())
    except LookupError as exc:
        raise AgentApiError(status.HTTP_404_NOT_FOUND, 1100, str(exc)) from exc
    except JavaToolError as exc:
        raise AgentApiError(status.HTTP_403_FORBIDDEN, exc.code, exc.message) from exc
    except ValueError as exc:
        raise AgentApiError(status.HTTP_400_BAD_REQUEST, 1200, str(exc)) from exc
    finally:
        await client.aclose()


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> dict[str, Any]:
    if not authorization:
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")
    run = await _owned_run(run_id, _require_user_id(x_user_id, authorization))
    task = run_registry.cancel(run_id)
    if task is None:
        if run.status == "cancelled":
            return ok(run.model_dump())
        raise AgentApiError(status.HTTP_409_CONFLICT, 1200, "没有可取消的运行中任务")
    try:
        await asyncio.wait_for(task, timeout=2)
    except (TimeoutError, asyncio.CancelledError):
        pass
    current = await AgentService.get(run_id) or run
    return ok(current.model_dump())


@router.post("/stream")
async def stream_run(
    request: AgentRunRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    # 规则注入开关：auto（默认）/ off。整条链路一起关，
    # 这样「两臂对照」才测的是同一份代码、只差一个开关。
    x_lessons: Annotated[str | None, Header(alias="X-Lessons")] = None,
    client: JavaToolClient = Depends(_client),  # noqa: B008
    llm: LlmClient = Depends(_llm),  # noqa: B008
) -> EventSourceResponse:
    if not authorization:
        await client.aclose()
        await llm.aclose()
        raise AgentApiError(status.HTTP_401_UNAUTHORIZED, 1002, "缺少 Authorization")

    user_id = _require_user_id(x_user_id, authorization)
    # 并发闸门放在返回 EventSourceResponse 之前：超限走普通 JSON（HTTP 200 + code 1200），
    # 前端不必先解析 SSE 才知道被拒。按平台约定不返回 HTTP 429。
    try:
        slot = await run_limiter.acquire(user_id)
    except Exception:
        await client.aclose()
        await llm.aclose()
        raise
    run_id = str(uuid.uuid4())

    async def events() -> AsyncIterator[dict[str, str]]:
        task = asyncio.current_task()
        if task is not None:
            run_registry.register(run_id, task)
        try:
            yield {
                "event": "run.started",
                "data": _sse_data(
                    ok(
                        {
                            "runId": run_id,
                            "goal": request.goal,
                            "conversationId": request.conversation_id,
                        }
                    )
                ),
            }
            sent = 0
            last: AgentRun | None = None
            # AgentService.stream 是异步生成器：直接 async for 时在两次状态之间
            # 无法插话，而 generate_page 的 tool.progress 必须与状态交错实时下发。
            # 所以单独起一个任务把「状态 + 进度」都放进队列，这里交替 yield 出去。
            progress_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            run_queue: asyncio.Queue[AgentRun | BaseException | None] = asyncio.Queue()

            async def pump() -> None:
                try:
                    with progress_scope(progress_queue.put_nowait):
                        async for item in AgentService(client, llm).stream(
                            request, authorization, run_id=run_id, user_id=user_id,
                            lesson_mode="off"
                            if (x_lessons or "").strip().lower() == "off"
                            else "auto",
                        ):
                            await run_queue.put(item)
                    await run_queue.put(None)
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001 - 由消费端原样抛出
                    await run_queue.put(exc)

            pump_task = asyncio.create_task(pump())
            try:
                while True:
                    run_get = asyncio.create_task(run_queue.get())
                    progress_get = asyncio.create_task(progress_queue.get())
                    done, pending = await asyncio.wait(
                        {run_get, progress_get},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if progress_get in done:
                        yield {
                            "event": "step.progress",
                            "data": _sse_data(ok(progress_get.result())),
                        }
                    if run_get in done:
                        item = run_get.result()
                        if item is None:
                            break
                        if isinstance(item, BaseException):
                            raise item
                        # 单个 run 可能只有 2~4 个状态；每来一个就续期，TTL 只需覆盖最长的单步耗时
                        await run_limiter.renew(slot)
                        for step in item.steps[sent:]:
                            yield {
                                "event": "step.completed",
                                "data": _sse_data(ok(step.model_dump())),
                            }
                        sent = len(item.steps)
                        last = item
            finally:
                if not pump_task.done():
                    pump_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pump_task
            if last is None:
                raise RuntimeError("Agent 没有返回运行状态")
            if last.status == "succeeded":
                yield {"event": "run.completed", "data": _sse_data(ok(last.model_dump()))}
            else:
                failed = last.model_dump()
                failed["runId"] = last.id
                yield {
                    "event": "run.failed",
                    "data": _sse_data(
                        fail_data(1200, last.error or "Agent 执行失败", failed)
                    ),
                }
        finally:
            await run_limiter.release(slot)
            run_registry.unregister(run_id)
            await client.aclose()
            await llm.aclose()

    return EventSourceResponse(
        events(),
        # Steps can run for minutes without producing events (plan/generate plus one
        # retry). Send an explicit envelope ping so clients never mistake the silence
        # for a dead connection.
        ping=PING_INTERVAL_SECONDS,
        ping_message_factory=lambda: ServerSentEvent(
            event="ping", data=_sse_data(ok({}))
        ),
    )
