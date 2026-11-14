import uuid

from app.agent.graph import AgentGraph
from app.agent.models import AgentRun, AgentRunRequest, AgentStep
from app.agent.store import run_store
from app.clients.java import JavaToolClient
from app.clients.llm import LlmClient


class AgentService:
    """Read-only Agent backed by a deterministic LangGraph."""

    def __init__(self, client: JavaToolClient, llm: LlmClient | None = None) -> None:
        self._graph = AgentGraph(client, llm)

    async def run(self, request: AgentRunRequest, authorization: str) -> AgentRun:
        run = AgentRun(
            id=str(uuid.uuid4()),
            goal=request.goal,
            page_id=request.page_id,
            status="running",
        )
        await run_store.save(run)
        try:
            state = await self._graph.run(request.goal, request.page_id, authorization)
            run.steps = [AgentStep(**step) for step in state.get("steps", [])]
            run.result = state.get("result")
            run.answer = state.get("final_answer")
            await run_store.save(run)
            if state.get("error"):
                run.status = "failed"
                run.error = state["error"]
            else:
                run.status = "succeeded"
        except Exception as exc:  # noqa: BLE001 - run should persist failure
            run.status = "failed"
            run.error = str(exc)
        await run_store.save(run)
        return run

    @staticmethod
    async def get(run_id: str) -> AgentRun | None:
        return await run_store.get(run_id)
