import time
import uuid
from typing import Any, ClassVar

from app.agent.models import AgentRun, AgentRunRequest, AgentStep
from app.clients.java import JavaToolClient, JavaToolError


class AgentService:
    """First read-only Agent workflow.

    This is deliberately not an LLM loop yet. It proves the Python -> Java tool boundary,
    run state and step trace without touching business data.
    """

    _runs: ClassVar[dict[str, AgentRun]] = {}

    def __init__(self, client: JavaToolClient) -> None:
        self._client = client

    async def run(self, request: AgentRunRequest, authorization: str) -> AgentRun:
        run = AgentRun(
            id=str(uuid.uuid4()),
            goal=request.goal,
            page_id=request.page_id,
            status="running",
        )
        self._runs[run.id] = run
        try:
            if request.page_id:
                await self._step(
                    run,
                    tool="get_page",
                    call=lambda: self._client.get_page(request.page_id, authorization),
                    summarize=self._summarize_page,
                )
            else:
                await self._step(
                    run,
                    tool="search_knowledge",
                    call=lambda: self._client.search_knowledge(
                        request.goal, authorization, page=1, page_size=5
                    ),
                    summarize=self._summarize_search,
                )
            run.status = "succeeded"
        except JavaToolError as exc:
            run.status = "failed"
            run.error = f"{exc.code}: {exc.message}"
        except Exception as exc:  # noqa: BLE001 - run should persist failure
            run.status = "failed"
            run.error = str(exc)
        return run

    @classmethod
    def get(cls, run_id: str) -> AgentRun | None:
        return cls._runs.get(run_id)

    async def _step(
        self,
        run: AgentRun,
        tool: str,
        call: Any,
        summarize: Any,
    ) -> None:
        started = time.perf_counter()
        try:
            data = await call()
        except Exception:
            run.steps.append(
                AgentStep(
                    index=len(run.steps) + 1,
                    tool=tool,
                    status="failed",
                    latency_ms=int((time.perf_counter() - started) * 1000),
                )
            )
            raise
        run.steps.append(
            AgentStep(
                index=len(run.steps) + 1,
                tool=tool,
                status="succeeded",
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
        )
        run.result = summarize(data)

    @staticmethod
    def _summarize_page(data: dict[str, Any]) -> dict[str, Any]:
        return {
            "pageId": data.get("pageId"),
            "pageName": data.get("pageName"),
            "moduleId": data.get("moduleId"),
            "version": data.get("version"),
            "elementCount": len(data.get("elements") or []),
        }

    @staticmethod
    def _summarize_search(data: dict[str, Any]) -> dict[str, Any]:
        items = data.get("list") or []
        return {
            "total": data.get("total"),
            "returned": len(items),
            "fallback": data.get("fallback"),
            "citations": data.get("citations") or [],
            "preview": [
                {
                    "documentId": item.get("documentId"),
                    "title": item.get("title") or item.get("documentTitle"),
                    "score": item.get("score"),
                }
                for item in items[:5]
                if isinstance(item, dict)
            ],
        }
