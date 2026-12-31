import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

from free_agent.agent.approve import AgentApproveRequest
from free_agent.agent.conversation_store import conversation_store
from free_agent.agent.graph import AgentGraph, AgentState
from free_agent.agent.models import (
    AgentConversation,
    AgentConversationDetail,
    AgentConversationGroup,
    AgentMessage,
    AgentMessageImage,
    AgentRun,
    AgentRunRequest,
    AgentStep,
)
from free_agent.agent.publish import AgentPublishRequest
from free_agent.agent.registry import run_registry
from free_agent.agent.schema import normalize_dotted_keys, top_block_names
from free_agent.agent.store import run_store
from free_agent.clients.java import JavaToolClient
from free_agent.clients.llm import LlmClient

logger = logging.getLogger(__name__)

STALE_RUN_SECONDS = 10 * 60

# 历史里最多回放多少条消息（与 graph 的 history 截断无关，这里只决定取多少条喂给摘要）
HISTORY_WINDOW = 10


def _history_line(message: AgentMessage) -> str:
    """把一条历史消息压成一行。

    带过参考图的轮次追加标记：历史本身是纯文本，不给标记的话，后续调整轮
    （默认不再重发图片）模型就不知道"有截图可依"。
    """
    marker = " [附带参考图]" if message.image_ids else ""
    return f"{message.role}: {message.content}{marker}"


def _normalize_page_version(value: object) -> str:
    """页面版本号归一：语义化字符串原样返回；旧整数（14 / "14"）按补丁位平移为 1.0.14。"""
    text = str(value).strip()
    if text.isdigit():
        return f"1.0.{text}"
    return text


def _already_seen_images(messages: list[AgentMessage]) -> set[str]:
    """本会话里**已成功用过**的参考图 id。

    只算成功的轮次：失败的 run 没把图用起来（比如上游超时），重试时还得把图给它，
    否则模型会拿着一句"按截图改"却没有图。
    """
    succeeded_runs = {
        message.run_id
        for message in messages
        if message.role == "assistant" and message.run_status == "succeeded"
    }
    seen: set[str] = set()
    for message in messages:
        if message.role == "user" and message.run_id in succeeded_runs:
            seen.update(message.image_ids)
    return seen


def _images_to_send(request: AgentRunRequest, already_seen: set[str]) -> list[str]:
    """这一轮真正要发给 Java 的图片 id。

    默认跳过已成功用过的图（反复调整时省 token）；``resendImages=true`` 时全发。
    """
    if not request.image_ids:
        return []
    if request.resend_images:
        return list(request.image_ids)
    skipped = [item for item in request.image_ids if item in already_seen]
    if skipped:
        logger.info(
            "跳过重复参考图 conversation=%s skipped=%d/%d",
            request.conversation_id,
            len(skipped),
            len(request.image_ids),
        )
    return [item for item in request.image_ids if item not in already_seen]


def _image_ref(image_id: str, detail: dict[str, Any] | None) -> AgentMessageImage:
    """把 free-ai 的图片元数据转成消息里的展示快照。

    拿不到元数据（已过期 / 已删除 / free-ai 暂时不可用）时只留 id：
    历史消息至少要能显示「这张图当时存在」，不该因为元数据缺失整条消息报错。
    """
    if not detail:
        return AgentMessageImage(image_id=image_id)
    expires = detail.get("expiresAt")
    return AgentMessageImage(
        image_id=image_id,
        filename=detail.get("filename"),
        content_type=detail.get("contentType"),
        size=int(detail["size"]) if detail.get("size") is not None else None,
        width=detail.get("width"),
        height=detail.get("height"),
        expires_at=str(expires) if expires else None,
    )


class AgentService:
    """Agent with per-run ReAct and optional conversation history."""

    def __init__(self, client: JavaToolClient, llm: LlmClient | None = None) -> None:
        self._client = client
        self._graph = AgentGraph(client, llm)

    @staticmethod
    def _build_result(state: AgentState) -> dict[str, Any] | None:
        last = state.get("result")
        if not isinstance(last, dict):
            return None
        observations = state.get("observations", [])
        tools = [item.get("tool") for item in observations if isinstance(item, dict)]
        result = dict(last)
        artifacts: dict[str, Any] = {}
        kind = "noop"
        summary: dict[str, Any] = {}
        if "modify_page" in tools:
            kind = "page_modify"
            schema = result.get("schema")
            if isinstance(schema, dict):
                artifacts["schema"] = schema
            if isinstance(result.get("diff"), dict):
                artifacts["diff"] = result["diff"]
            if isinstance(result.get("validation"), dict):
                artifacts["validation"] = result["validation"]
            summary = _page_summary(schema, result)
        elif "generate_page" in tools:
            kind = "page_draft"
            schema = result.get("schema")
            if isinstance(schema, dict):
                artifacts["schema"] = schema
            if isinstance(result.get("validation"), dict):
                artifacts["validation"] = result["validation"]
            summary = _page_summary(schema, result)
        elif "plan_page" in tools:
            kind = "plan"
            plan = result.get("plan")
            artifacts["planId"] = result.get("planId")
            if isinstance(plan, dict):
                artifacts["plan"] = plan
            summary = {
                key: result.get(key)
                for key in (
                    "planId",
                    "confidence",
                    "sectionCount",
                    "citationCount",
                    "openQuestionCount",
                    "riskCount",
                )
                if key in result
            }
        elif "search_knowledge" in tools:
            kind = "search"
            summary = {
                key: result.get(key)
                for key in ("total", "returned", "fallback")
                if key in result
            }
            if isinstance(result.get("citations"), list):
                artifacts["citations"] = result["citations"]
        elif "list_components" in tools:
            kind = "components"
            summary = {"total": result.get("total")}
        elif "list_metrics" in tools:
            kind = "metrics"
            summary = {"total": result.get("total")}
        elif "list_materials" in tools:
            kind = "materials"
            summary = {"total": result.get("total"), "items": result.get("items") or []}
        elif "get_page" in tools:
            kind = "page"
            summary = {
                key: result.get(key)
                for key in ("pageId", "pageName", "version", "topLevelElementCount")
                if key in result
            }
        result["agent"] = {"kind": kind, "summary": summary, "artifacts": artifacts}
        return result

    async def run(
        self, request: AgentRunRequest, authorization: str, user_id: str = ""
    ) -> AgentRun:
        final: AgentRun | None = None
        async for run in self.stream(request, authorization, user_id=user_id):
            final = run
        if final is None:
            raise RuntimeError("Agent run produced no state")
        return final

    async def stream(
        self,
        request: AgentRunRequest,
        authorization: str,
        run_id: str | None = None,
        user_id: str = "",
        lesson_mode: str = "auto",
    ) -> AsyncGenerator[AgentRun, None]:
        conversation: AgentConversation | None = None
        history = ""
        already_seen: set[str] = set()
        base_schema: dict[str, Any] | None = (
            normalize_dotted_keys(request.page_schema) if request.page_schema else None
        )
        page_id = request.page_id

        if request.conversation_id:
            conversation = await conversation_store.get(request.conversation_id)
            if conversation is None or (user_id and conversation.user_id != user_id):
                raise LookupError("conversation not found")
            page_id = page_id or conversation.page_id
            messages = await conversation_store.messages(conversation.id)
            history = "\n".join(
                _history_line(message) for message in messages[-HISTORY_WINDOW:]
            )
            already_seen = _already_seen_images(messages)
            if conversation.last_run_id:
                previous = await run_store.get(conversation.last_run_id)
                if previous is not None:
                    page_id = page_id or previous.page_id
                    if isinstance(previous.result, dict):
                        candidate = previous.result.get("schema")
                        if isinstance(candidate, dict):
                            base_schema = normalize_dotted_keys(candidate)
                    if base_schema is None and request.page_schema:
                        base_schema = normalize_dotted_keys(request.page_schema)

        run = AgentRun(
            id=run_id or str(uuid.uuid4()),
            user_id=user_id,
            conversation_id=conversation.id if conversation else None,
            goal=request.goal,
            page_id=page_id,
            module_id=request.module_id,
            base_version=request.base_version,
            image_ids=list(request.image_ids),
            status="running",
            created_at=datetime.now(UTC).isoformat(),
        )
        if conversation is not None:
            # 记录**完整**的 imageIds（不是本轮实际发送的子集），
            # 下一轮据此判断"这张图已经成功用过了"。
            # 同时把元数据抓成快照落库：刷新页面后前端要显示缩略图、
            # 文件名与过期时间，而图片 7 天后就从 free-ai 消失了。
            await conversation_store.append(
                conversation.id,
                run.id,
                "user",
                request.goal,
                image_ids=request.image_ids,
                images=await self._resolve_images(request.image_ids, authorization),
            )
        await run_store.save(run)
        images_to_send = _images_to_send(request, already_seen)
        try:
            yield run.model_copy(deep=True)
            async for state in self._graph.stream(
                request.goal,
                page_id,
                authorization,
                history=history,
                base_schema=base_schema,
                mode=request.mode,
                module_id=request.module_id,
                image_ids=images_to_send,
                # 本轮的 run.id 作为追踪 id 透传给 free-ai：前端只拿得到这个值，
                # 靠它把「用户采没采用」挂回那次生成的质量指标（见 java.py 的 TRACE_HEADER）。
                run_id=run.id,
                # 规则注入开关：off 时既不取决策规则，也不向下游透传注入
                lesson_mode=lesson_mode,
            ):
                run.steps = [AgentStep(**step) for step in state.get("steps", [])]
                run.result = self._build_result(state)
                run.answer = state.get("final_answer")
                run.approval_required = bool(
                    isinstance(run.result, dict) and run.result.get("schema") is not None
                )
                empty_reason = _empty_page_reason(run.result)
                if state.get("error"):
                    run.status = "failed"
                    run.error = state["error"]
                elif empty_reason:
                    # A page action that produced nothing must not look successful:
                    # users would otherwise try to apply an empty schema.
                    run.status = "failed"
                    run.error = empty_reason
                    run.answer = f"执行失败：{empty_reason}"
                    run.approval_required = False
                elif state.get("action") == "final":
                    run.status = "succeeded"
                await run_store.save(run)
                yield run.model_copy(deep=True)
        except asyncio.CancelledError:
            run.status = "cancelled"
            # The cancel API stops the task explicitly; any other cancellation
            # comes from the client dropping the SSE connection.
            reason = (
                "运行已取消"
                if run_registry.was_cancelled(run.id)
                else "客户端断开连接"
            )
            run.error = reason
            run.answer = f"执行已中断：{reason}"
            await run_store.save(run)
            raise
        except Exception as exc:  # noqa: BLE001 - run should persist failure
            run.status = "failed"
            run.error = str(exc)
            await run_store.save(run)
            yield run.model_copy(deep=True)
        finally:
            # The client may abort mid-run. Starlette closes the async generator,
            # which surfaces as GeneratorExit rather than CancelledError, so the
            # run would otherwise stay "running" forever and block the conversation.
            if run.status == "running":
                run.status = "cancelled"
                run.error = "客户端断开连接"
                run.answer = "执行已中断：客户端断开连接"
                await run_store.save(run)
            if conversation is not None:
                agent_result = (
                    run.result.get("agent") if isinstance(run.result, dict) else None
                )
                if not isinstance(agent_result, dict):
                    agent_result = {}
                await conversation_store.append(
                    conversation.id,
                    run.id,
                    "assistant",
                    run.answer or run.error or "",
                    kind=agent_result.get("kind"),
                    summary=agent_result.get("summary"),
                    run_status=run.status,
                )
                conversation.page_id = run.page_id or conversation.page_id
                conversation.last_run_id = run.id
                await conversation_store.save(conversation)

    @staticmethod
    async def create_conversation(
        user_id: str, title: str = "", page_id: str | None = None
    ) -> AgentConversation:
        return await conversation_store.create(user_id, title, page_id)

    @staticmethod
    async def get_conversation(
        conversation_id: str, user_id: str = ""
    ) -> AgentConversationDetail:
        conversation = await conversation_store.get(conversation_id)
        if conversation is None or (user_id and conversation.user_id != user_id):
            raise LookupError("conversation not found")
        messages = await conversation_store.messages(conversation_id)
        last_run_status: str | None = None
        if conversation.last_run_id:
            last_run = await AgentService.get(conversation.last_run_id)
            if last_run is not None:
                last_run_status = last_run.status
        return AgentConversationDetail(
            conversation=conversation,
            messages=messages,
            last_run_status=last_run_status,
        )

    @staticmethod
    async def list_conversations(
        user_id: str,
        page: int = 1,
        page_size: int = 20,
        group_id: str | None = None,
        include_archived: bool = False,
    ) -> tuple[list[AgentConversation], int]:
        return await conversation_store.list_conversations(
            user_id, page, page_size, group_id=group_id, include_archived=include_archived
        )

    # ------------------------------------------------------------ 会话整理
    #
    # 所有权校验统一走 _owned_conversation：不存在与越权都返回同一句，
    # 避免调用方据此枚举别人的会话 id。

    @staticmethod
    async def _owned_conversation(
        conversation_id: str, user_id: str
    ) -> AgentConversation:
        conversation = await conversation_store.get(conversation_id)
        if conversation is None or (user_id and conversation.user_id != user_id):
            raise LookupError("conversation not found")
        return conversation

    @staticmethod
    async def rename_conversation(
        conversation_id: str, user_id: str, title: str
    ) -> AgentConversation:
        await AgentService._owned_conversation(conversation_id, user_id)
        renamed = await conversation_store.rename(conversation_id, title.strip())
        if renamed is None:
            raise LookupError("conversation not found")
        return renamed

    @staticmethod
    async def archive_conversation(
        conversation_id: str, user_id: str, archived: bool
    ) -> AgentConversation:
        await AgentService._owned_conversation(conversation_id, user_id)
        updated = await conversation_store.archive(conversation_id, archived)
        if updated is None:
            raise LookupError("conversation not found")
        return updated

    @staticmethod
    async def move_conversation(
        conversation_id: str, user_id: str, group_id: str | None
    ) -> AgentConversation:
        await AgentService._owned_conversation(conversation_id, user_id)
        if group_id is not None:
            group = await conversation_store.get_group(group_id, user_id)
            if group is None:
                raise LookupError("group not found")
        moved = await conversation_store.move(conversation_id, group_id)
        if moved is None:
            raise LookupError("conversation not found")
        return moved

    @staticmethod
    async def delete_conversation(conversation_id: str, user_id: str) -> AgentConversation:
        # 用 include_deleted=True 读：重复删除要幂等成功，而不是第二次变成 404。
        conversation = await conversation_store.get(conversation_id, include_deleted=True)
        if conversation is None or (user_id and conversation.user_id != user_id):
            raise LookupError("conversation not found")
        deleted = await conversation_store.soft_delete(conversation_id)
        if deleted is None:
            raise LookupError("conversation not found")
        return deleted

    # -------------------------------------------------------------- 分组

    @staticmethod
    async def create_group(user_id: str, name: str) -> AgentConversationGroup:
        return await conversation_store.create_group(user_id, name.strip())

    @staticmethod
    async def list_groups(user_id: str) -> list[AgentConversationGroup]:
        return await conversation_store.list_groups(user_id)

    @staticmethod
    async def rename_group(
        group_id: str, user_id: str, name: str
    ) -> AgentConversationGroup:
        group = await conversation_store.rename_group(group_id, user_id, name.strip())
        if group is None:
            raise LookupError("group not found")
        return group

    @staticmethod
    async def reorder_groups(
        user_id: str, ids: list[str]
    ) -> list[AgentConversationGroup]:
        return await conversation_store.reorder_groups(user_id, ids)

    @staticmethod
    async def delete_group(
        group_id: str, user_id: str
    ) -> tuple[list[AgentConversation], bool]:
        moved = await conversation_store.delete_group(group_id, user_id)
        return moved, True

    async def _resolve_images(
        self, image_ids: list[str], authorization: str
    ) -> list[AgentMessageImage]:
        """把本轮 imageIds 抓成元数据快照。

        每轮最多 4 张（请求体已限制），所以这里是 ≤4 次串行调用，
        换来的是「读历史消息零额外请求」，比每次 GET 会话详情再回查划算得多。
        任何单张失败都只降级成「只有 id」，不影响 run。
        """
        refs: list[AgentMessageImage] = []
        for image_id in image_ids:
            try:
                detail = await self._client.get_image_detail(image_id, authorization)
            except Exception as exc:  # noqa: BLE001 - 元数据缺失不该阻断 run
                logger.warning("读取参考图元数据失败 id=%s: %s", image_id, exc)
                detail = None
            refs.append(_image_ref(image_id, detail))
        return refs

    async def approve(
        self,
        run_id: str,
        request: AgentApproveRequest,
        authorization: str,
        user_id: str = "",
    ) -> AgentRun:
        run = await self._owned(run_id, user_id)
        if not isinstance(run.result, dict) or not isinstance(run.result.get("schema"), dict):
            raise ValueError("该 Run 没有可保存的 PageSchema")  # noqa: TRY004
        schema = normalize_dotted_keys(run.result["schema"])
        page_id = request.page_id or run.page_id
        if page_id:
            if run.base_version is not None:
                current = await self._client.get_page(page_id, authorization)
                current_version = current.get("version")
                if current_version is not None and (
                    _normalize_page_version(current_version)
                    != _normalize_page_version(run.base_version)
                ):
                    raise ValueError("页面已被修改，请刷新后重试")
            await self._client.update_page(page_id, schema, authorization)
        else:
            if not run.module_id:
                raise ValueError("缺少模块 ID，无法创建页面")  # noqa: TRY004
            name = request.name or run.goal[:80] or "Agent 页面草稿"
            created = await self._client.create_page(
                name, request.description, authorization, module_id=run.module_id
            )
            page_id = str(created.get("id") or "")
            if not page_id:
                raise ValueError("创建页面未返回 id")
            await self._client.update_page(page_id, schema, authorization)
        run.saved_page_id = page_id
        run.approval_required = False
        await run_store.save(run)
        return run

    async def publish(
        self,
        run_id: str,
        request: AgentPublishRequest,
        authorization: str,
        user_id: str = "",
    ) -> AgentRun:
        run = await self._owned(run_id, user_id)
        if not run.saved_page_id:
            raise ValueError("该 Run 还没有保存页面草稿")
        await self._client.publish_page(run.saved_page_id, request.env, authorization)
        run.published = True
        await run_store.save(run)
        return run

    async def _owned(self, run_id: str, user_id: str) -> AgentRun:
        run = await run_store.get(run_id)
        if run is None or (user_id and run.user_id != user_id):
            raise LookupError("run not found")
        return run

    @staticmethod
    async def get(run_id: str) -> AgentRun | None:
        run = await run_store.get(run_id)
        if run is None:
            return None
        await AgentService._reconcile(run)
        return run

    @staticmethod
    async def _reconcile(run: AgentRun) -> None:
        """A run still marked "running" with no live task is dead.

        The process may have crashed or been killed mid-run; without this the
        frontend keeps polling forever.
        """
        if run.status != "running" or run_registry.is_active(run.id):
            return
        if not _older_than(run.created_at, STALE_RUN_SECONDS):
            return
        run.status = "failed"
        run.error = run.error or "运行中断：服务重启或连接中断，请重新发起"
        if run.answer in (None, "", "已完成"):
            run.answer = "执行失败：运行中断，请重新发起"
        await run_store.save(run)

    @staticmethod
    async def list(
        user_id: str, page: int = 1, page_size: int = 20, status: str | None = None
    ) -> tuple[list[AgentRun], int]:
        runs, total = await run_store.list(user_id, page, page_size, status)
        # The list must not keep advertising dead runs as "running"; the same
        # reconcile used by GET also fixes the page being returned here.
        for run in runs:
            if run.status == "running":
                await AgentService._reconcile(run)
        if status == "running":
            runs = [run for run in runs if run.status == "running"]
            total = len(runs)
        return runs, total


def _older_than(value: str | None, seconds: int) -> bool:
    if not value:
        return True
    try:
        created = datetime.fromisoformat(value)
    except ValueError:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return (datetime.now(UTC) - created).total_seconds() > seconds


def _page_summary(schema: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Stable, small summary for lists and conversation bubbles."""
    summary: dict[str, Any] = {}
    validation = result.get("validation")
    if isinstance(validation, dict):
        # Validation runs for both整页生成 and 局部修改; only expose counters when the
        # validator really returned a report, so no field is ever unbacked.
        for key in ("validated", "errorCount", "warningCount"):
            if key in result:
                summary[key] = result[key]
    if isinstance(schema, dict):
        name = schema.get("pageName")
        if name:
            summary["pageName"] = name
        blocks = top_block_names(schema)
        if blocks:
            summary["blockCount"] = len(blocks)
            summary["blockNames"] = blocks
    top_level = result.get("topLevelElementCount")
    if isinstance(top_level, int):
        summary["topLevelElementCount"] = top_level
    if isinstance(result.get("diff"), dict):
        diff = result["diff"]
        summary["diffCount"] = sum(
            len(diff.get(key) or []) for key in ("added", "removed", "modified")
        )
    return summary



def _empty_page_reason(result: Any) -> str | None:
    """Detect a page action that produced no usable schema.

    free-ai can finish with an empty result (model returned nothing usable) while
    still reporting success. Marking that as failed keeps the UI honest.
    """
    if not isinstance(result, dict):
        return None
    agent = result.get("agent")
    if not isinstance(agent, dict):
        return None
    if agent.get("kind") not in ("page_draft", "page_modify"):
        return None
    schema = (agent.get("artifacts") or {}).get("schema")
    if not isinstance(schema, dict):
        return "页面生成结果缺失，请调整描述后重试"
    elements = schema.get("elements")
    if not isinstance(elements, list) or not elements:
        return "页面生成结果为空，请调整描述后重试"
    return None
