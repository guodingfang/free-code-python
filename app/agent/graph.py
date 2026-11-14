from collections.abc import Awaitable, Callable
from typing import Any, TypedDict, cast

from langgraph.graph import END, START, StateGraph

from app.clients.java import JavaToolClient, JavaToolError
from app.clients.llm import LlmClient


class AgentState(TypedDict, total=False):
    goal: str
    page_id: str | None
    authorization: str
    action: str
    steps: list[dict[str, Any]]
    result: dict[str, Any] | None
    error: str | None


class AgentGraph:
    """Deterministic LangGraph with an optional LLM router.

    The graph keeps orchestration out of the HTTP layer. The LLM only chooses a tool;
    Java remains the authority for permissions and data.
    """

    def __init__(self, client: JavaToolClient, llm: LlmClient | None = None) -> None:
        self._client = client
        self._llm = llm
        self._graph = self._build()

    async def run(
        self, goal: str, page_id: str | None, authorization: str
    ) -> AgentState:
        return cast(AgentState, await self._graph.ainvoke(
            {
                "goal": goal,
                "page_id": page_id,
                "authorization": authorization,
                "steps": [],
                "result": None,
                "error": None,
            }
        ))

    def _build(self) -> Any:
        graph = StateGraph(AgentState)
        graph.add_node("route", self._route)
        graph.add_node("get_page", self._get_page)
        graph.add_node("search_knowledge", self._search)
        graph.add_node("list_components", self._list_components)
        graph.add_node("list_metrics", self._list_metrics)
        graph.add_node("plan_page", self._plan_page)
        graph.add_edge(START, "route")
        graph.add_conditional_edges(
            "route",
            self._next_action,
            {
                "get_page": "get_page",
                "search_knowledge": "search_knowledge",
                "list_components": "list_components",
                "list_metrics": "list_metrics",
                "plan_page": "plan_page",
            },
        )
        graph.add_edge("get_page", END)
        graph.add_edge("search_knowledge", END)
        graph.add_edge("list_components", END)
        graph.add_edge("list_metrics", END)
        graph.add_edge("plan_page", END)
        return graph.compile()

    async def _route(self, state: AgentState) -> AgentState:
        if state.get("page_id"):
            return {"action": "get_page"}
        if self._llm is not None and self._llm.enabled:
            action = await self._llm.route(state["goal"])
            if action:
                return {"action": action}
        return {"action": "search_knowledge"}

    @staticmethod
    def _next_action(state: AgentState) -> str:
        return state.get("action", "search_knowledge")

    async def _get_page(self, state: AgentState) -> AgentState:
        return await self._call(
            state,
            tool="get_page",
            call=lambda: self._client.get_page(state["page_id"] or "", state["authorization"]),
            summarize=self._summarize_page,
        )

    async def _search(self, state: AgentState) -> AgentState:
        return await self._call(
            state,
            tool="search_knowledge",
            call=lambda: self._client.search_knowledge(
                state["goal"], state["authorization"], page=1, page_size=5
            ),
            summarize=self._summarize_search,
        )

    async def _list_components(self, state: AgentState) -> AgentState:
        return await self._call(
            state,
            tool="list_components",
            call=lambda: self._client.list_components(
                state["authorization"], keyword=state["goal"], page=1, page_size=20
            ),
            summarize=self._summarize_components,
        )

    async def _list_metrics(self, state: AgentState) -> AgentState:
        return await self._call(
            state,
            tool="list_metrics",
            call=lambda: self._client.list_metrics(state["authorization"], page=1, page_size=50),
            summarize=self._summarize_metrics,
        )

    async def _plan_page(self, state: AgentState) -> AgentState:
        return await self._call(
            state,
            tool="plan_page",
            call=lambda: self._client.plan_page(
                state["goal"], state["authorization"], page_id=state.get("page_id")
            ),
            summarize=self._summarize_plan,
        )

    async def _call(
        self,
        state: AgentState,
        tool: str,
        call: Callable[[], Awaitable[dict[str, Any]]],
        summarize: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> AgentState:
        import time

        started = time.perf_counter()
        try:
            data = await call()
        except JavaToolError as exc:
            return {
                "error": f"{exc.code}: {exc.message}",
                "steps": [
                    *state.get("steps", []),
                    {
                        "index": len(state.get("steps", [])) + 1,
                        "tool": tool,
                        "status": "failed",
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                    },
                ],
            }
        return {
            "result": summarize(data),
            "steps": [
                *state.get("steps", []),
                {
                    "index": len(state.get("steps", [])) + 1,
                    "tool": tool,
                    "status": "succeeded",
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                },
            ],
        }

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

    @staticmethod
    def _summarize_components(data: dict[str, Any]) -> dict[str, Any]:
        items = data.get("list") or []
        return {
            "total": data.get("total"),
            "returned": len(items),
            "types": [
                {"type": item.get("type"), "name": item.get("name")}
                for item in items[:20]
                if isinstance(item, dict)
            ],
        }

    @staticmethod
    def _summarize_plan(data: dict[str, Any]) -> dict[str, Any]:
        sections = data.get("sections")
        citations = data.get("citations")
        questions = data.get("openQuestions")
        risks = data.get("risks")
        return {
            "planId": data.get("planId"),
            "summary": data.get("summary"),
            "confidence": data.get("confidence"),
            "sectionCount": len(sections) if isinstance(sections, list) else 0,
            "citationCount": len(citations) if isinstance(citations, list) else 0,
            "openQuestionCount": len(questions) if isinstance(questions, list) else 0,
            "riskCount": len(risks) if isinstance(risks, list) else 0,
            "warnings": data.get("warnings") or [],
        }

    @staticmethod
    def _summarize_metrics(data: dict[str, Any]) -> dict[str, Any]:
        items = data.get("list") or []
        return {
            "total": data.get("total"),
            "returned": len(items),
            "metrics": [
                {"code": item.get("code"), "name": item.get("name"), "unit": item.get("unit")}
                for item in items[:50]
                if isinstance(item, dict)
            ],
        }
