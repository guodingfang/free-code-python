import asyncio
import uuid
from collections.abc import AsyncIterator

from app.agent.approve import AgentApproveRequest
from app.agent.graph import AgentGraph
from app.agent.models import AgentRun, AgentRunRequest, AgentStep
from app.agent.publish import AgentPublishRequest
from app.agent.schema import normalize_dotted_keys
from app.agent.store import run_store
from app.clients.java import JavaToolClient
from app.clients.llm import LlmClient


class AgentService:
    """Read-only Agent with an explicit approval step for writing a page draft."""

    def __init__(self, client: JavaToolClient, llm: LlmClient | None = None) -> None:
        self._client = client
        self._graph = AgentGraph(client, llm)

    async def run(self, request: AgentRunRequest, authorization: str) -> AgentRun:
        final: AgentRun | None = None
        async for run in self.stream(request, authorization):
            final = run
        if final is None:
            raise RuntimeError("Agent run produced no state")
        return final

    async def stream(
        self, request: AgentRunRequest, authorization: str, run_id: str | None = None
    ) -> AsyncIterator[AgentRun]:
        run = AgentRun(
            id=run_id or str(uuid.uuid4()),
            goal=request.goal,
            page_id=request.page_id,
            status="running",
        )
        await run_store.save(run)
        yield run.model_copy(deep=True)
        try:
            async for state in self._graph.stream(request.goal, request.page_id, authorization):
                run.steps = [AgentStep(**step) for step in state.get("steps", [])]
                run.result = state.get("result")
                run.answer = state.get("final_answer")
                run.approval_required = bool(
                    isinstance(run.result, dict) and run.result.get("schema") is not None
                )
                if state.get("error"):
                    run.status = "failed"
                    run.error = state["error"]
                elif state.get("action") == "final":
                    run.status = "succeeded"
                await run_store.save(run)
                yield run.model_copy(deep=True)
        except asyncio.CancelledError:
            run.status = "cancelled"
            await run_store.save(run)
            raise
        except Exception as exc:  # noqa: BLE001 - run should persist failure
            run.status = "failed"
            run.error = str(exc)
            await run_store.save(run)
            yield run.model_copy(deep=True)

    async def approve(
        self, run_id: str, request: AgentApproveRequest, authorization: str
    ) -> AgentRun:
        run = await run_store.get(run_id)
        if run is None:
            raise LookupError("run not found")
        if not isinstance(run.result, dict) or not isinstance(run.result.get("schema"), dict):
            raise ValueError("该 Run 没有可保存的 PageSchema")  # noqa: TRY004
        schema = normalize_dotted_keys(run.result["schema"])
        page_id = request.page_id or run.page_id
        if page_id:
            await self._client.update_page(page_id, schema, authorization)
        else:
            name = request.name or run.goal[:80] or "Agent 页面草稿"
            created = await self._client.create_page(name, request.description, authorization)
            page_id = str(created.get("id") or "")
            if not page_id:
                raise ValueError("创建页面未返回 id")
            await self._client.update_page(page_id, schema, authorization)
        run.saved_page_id = page_id
        run.approval_required = False
        await run_store.save(run)
        return run

    async def publish(
        self, run_id: str, request: AgentPublishRequest, authorization: str
    ) -> AgentRun:
        run = await run_store.get(run_id)
        if run is None:
            raise LookupError("run not found")
        if not run.saved_page_id:
            raise ValueError("该 Run 还没有保存页面草稿")
        await self._client.publish_page(run.saved_page_id, request.env, authorization)
        run.published = True
        await run_store.save(run)
        return run

    @staticmethod
    async def get(run_id: str) -> AgentRun | None:
        return await run_store.get(run_id)
