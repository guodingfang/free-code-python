import uuid
from typing import ClassVar

from app.agent.graph import AgentGraph
from app.agent.models import AgentRun, AgentRunRequest, AgentStep
from app.clients.java import JavaToolClient
from app.clients.llm import LlmClient


class AgentService:
    """Read-only Agent backed by a deterministic LangGraph."""

    _runs: ClassVar[dict[str, AgentRun]] = {}

    def __init__(self, client: JavaToolClient, llm: LlmClient | None = None) -> None:
        self._graph = AgentGraph(client, llm)

    async def run(self, request: AgentRunRequest, authorization: str) -> AgentRun:
        run = AgentRun(
            id=str(uuid.uuid4()),
            goal=request.goal,
            page_id=request.page_id,
            status="running",
        )
        self._runs[run.id] = run
        try:
            state = await self._graph.run(request.goal, request.page_id, authorization)
            run.steps = [AgentStep(**step) for step in state.get("steps", [])]
            run.result = state.get("result")
            run.answer = state.get("final_answer")
            if state.get("error"):
                run.status = "failed"
                run.error = state["error"]
            else:
                run.status = "succeeded"
        except Exception as exc:  # noqa: BLE001 - run should persist failure
            run.status = "failed"
            run.error = str(exc)
        return run

    @classmethod
    def get(cls, run_id: str) -> AgentRun | None:
        return cls._runs.get(run_id)
