from collections.abc import Awaitable, Callable
from typing import Any, TypedDict, cast

from langgraph.graph import END, START, StateGraph

from app.clients.java import JavaToolClient, JavaToolError


class AgentState(TypedDict, total=False):
    goal: str
    page_id: str | None
    authorization: str
    action: str
    steps: list[dict[str, Any]]
    result: dict[str, Any] | None
    error: str | None


class AgentGraph:
    """Deterministic LangGraph for the first read-only Agent.

    The graph keeps orchestration out of the HTTP layer. An LLM router can replace
    `route` later without changing the API contract.
    """

    def __init__(self, client: JavaToolClient) -> None:
        self._client = client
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
        graph.add_edge(START, "route")
        graph.add_conditional_edges(
            "route",
            self._next_action,
            {"page": "get_page", "search": "search_knowledge"},
        )
        graph.add_edge("get_page", END)
        graph.add_edge("search_knowledge", END)
        return graph.compile()

    async def _route(self, state: AgentState) -> AgentState:
        return {"action": "page" if state.get("page_id") else "search"}

    @staticmethod
    def _next_action(state: AgentState) -> str:
        return state.get("action", "search")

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
