import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar, TypedDict, cast

from langgraph.graph import END, START, StateGraph

from app.agent.diff import build_schema_diff
from app.agent.schema import normalize_dotted_keys, top_block_names
from app.clients.java import JavaToolClient, JavaToolError
from app.clients.llm import LlmClient


class AgentState(TypedDict, total=False):
    goal: str
    page_id: str | None
    authorization: str
    history: str
    base_schema: dict[str, Any] | None
    mode: str
    action: str
    steps: list[dict[str, Any]]
    result: dict[str, Any] | None
    observations: list[dict[str, Any]]
    iteration: int
    max_iterations: int
    final_answer: str | None
    error: str | None


def describe_schema(result: dict[str, Any]) -> str:
    """Human readable one-liner for a generated or modified page.

    Conversation history only stores text, so this line has to carry the parts a
    user needs to recognise the turn: page name, top-level blocks,校验 result.
    """
    schema = result.get("schema")
    if not isinstance(schema, dict):
        return "已完成页面处理"

    name = schema.get("pageName") or "未命名页面"
    blocks = top_block_names(schema)
    parts = [f"「{name}」"]
    if blocks:
        parts.append(f"{len(blocks)} 个区块：{'、'.join(blocks)}")
    else:
        parts.append("空页面")

    if result.get("validated") is True:
        warnings = len((result.get("validation") or {}).get("warnings") or [])
        parts.append("校验通过" if not warnings else f"校验通过（{warnings} 条提示）")
    elif result.get("validated") is False:
        errors = len((result.get("validation") or {}).get("errors") or [])
        parts.append("校验未通过" if not errors else f"校验未通过（{errors} 处问题）")
    else:
        parts.append("本次未做结构校验")

    diff = result.get("diff")
    if isinstance(diff, dict):
        touched = sum(len(diff.get(key) or []) for key in ("added", "removed", "modified"))
        if touched:
            parts.append(f"改动 {touched} 个元素")

    return "已生成页面草稿：" + "，".join(parts)


def _block_names(schema: dict[str, Any], limit: int = 6) -> list[str]:
    """Deprecated shim kept for readability of older call sites."""
    return top_block_names(schema, limit)


TRANSIENT_MARKERS = (
    "连接失败",
    "连接中断",
    "响应超时",
    "超时",
    "繁忙",
    "暂不可用",
    "稍后重试",
    "timeout",
    "Timeout",
)


def _is_transient(exc: JavaToolError) -> bool:
    """Upstream flakes are worth one retry; business rejections are not."""
    if exc.code == 5000:
        return True
    if exc.code != 1200:
        return False
    return any(marker in exc.message for marker in TRANSIENT_MARKERS)


class AgentGraph:
    """Bounded ReAct graph for read-only tools.

    reason -> act -> observe -> reason ... until final or max_iterations.
    With LLM disabled it degrades to one tool call followed by final.
    """

    TOOLS: ClassVar[set[str]] = {
        "get_page",
        "search_knowledge",
        "list_components",
        "list_metrics",
        "plan_page",
        "confirm_plan",
        "generate_page",
        "modify_page",
    }

    def __init__(
        self,
        client: JavaToolClient,
        llm: LlmClient | None = None,
        max_iterations: int = 4,
    ) -> None:
        self._client = client
        self._llm = llm
        self._max_iterations = max(1, max_iterations)
        self._graph = self._build()

    async def run(
        self,
        goal: str,
        page_id: str | None,
        authorization: str,
        history: str = "",
        base_schema: dict[str, Any] | None = None,
    ) -> AgentState:
        return cast(
            AgentState,
            await self._graph.ainvoke(
                {
                    "goal": goal,
                    "page_id": page_id,
                    "authorization": authorization,
                    "history": history,
                    "base_schema": base_schema,
                    "steps": [],
                    "observations": [],
                    "result": None,
                    "iteration": 0,
                    "max_iterations": self._max_iterations,
                    "final_answer": None,
                    "error": None,
                }
            ),
        )

    async def stream(
        self,
        goal: str,
        page_id: str | None,
        authorization: str,
        history: str = "",
        base_schema: dict[str, Any] | None = None,
        mode: str = "auto",
    ) -> AsyncIterator[AgentState]:
        async for state in self._graph.astream(
            {
                "goal": goal,
                "page_id": page_id,
                "authorization": authorization,
                "history": history,
                "base_schema": base_schema,
                "mode": mode,
                "steps": [],
                "observations": [],
                "result": None,
                "iteration": 0,
                "max_iterations": self._max_iterations,
                "final_answer": None,
                "error": None,
            },
            stream_mode="values",
        ):
            yield cast(AgentState, state)
    def _build(self) -> Any:
        graph = StateGraph(AgentState)
        graph.add_node("reason", self._reason)
        graph.add_node("act", self._act)
        graph.add_edge(START, "reason")
        graph.add_conditional_edges(
            "reason",
            self._should_continue,
            {"act": "act", "end": END},
        )
        graph.add_edge("act", "reason")
        return graph.compile()

    async def _reason(self, state: AgentState) -> AgentState:
        if state.get("error"):
            return {"action": "final", "final_answer": self._final_answer(state)}
        iteration = state.get("iteration", 0)
        if iteration >= state.get("max_iterations", self._max_iterations):
            return {"action": "final", "final_answer": self._final_answer(state)}
        if state.get("page_id") and iteration == 0 and not state.get("base_schema"):
            return {"action": "get_page"}
        rule_action = self._rule_action(state)
        if rule_action == "final":
            return {"action": "final", "final_answer": self._final_answer(state)}
        if rule_action:
            return {"action": rule_action}
        if self._llm is not None and self._llm.enabled:
            decision = await self._llm.next_action(
                state["goal"], state.get("observations", []), state.get("history", "")
            )
            if decision:
                action = decision.get("action")
                if action == "final":
                    return {
                        "action": "final",
                        "final_answer": decision.get("answer") or self._final_answer(state),
                    }
                if action in self.TOOLS:
                    return {"action": action}
        # Deterministic fallback: one search, then final.
        if not state.get("steps"):
            return {"action": "search_knowledge"}
        return {"action": "final", "final_answer": self._final_answer(state)}

    def _rule_action(self, state: AgentState) -> str | None:
        """Deterministic routing for high-confidence intents.

        The LLM handles ambiguous goals; common page-generation phrases must not
        fall through to list_components/list_metrics.
        """
        goal = state.get("goal", "")
        observations = state.get("observations", [])
        tools = {item.get("tool") for item in observations}
        base_schema = state.get("base_schema")
        mode = state.get("mode", "auto")
        create_intent = any(
            word in goal for word in ("新建", "创建", "从零", "重新生成", "整页")
        )
        modify_intent = mode == "modify" or (
            mode == "auto"
            and bool(base_schema)
            and not create_intent
            and any(
                word in goal
                for word in (
                    "改",
                    "修改",
                    "调整",
                    "增加",
                    "删除",
                    "替换",
                    "优化",
                    "再",
                    "大一点",
                    "小一点",
                    "标题",
                    "按钮",
                    "颜色",
                    "样式",
                )
            )
        )
        if modify_intent:
            if "modify_page" not in tools:
                return "modify_page"
            return "final"
        wants_generate = create_intent or any(
            word in goal
            for word in (
                "生成页面",
                "生成草稿",
                "出页面",
                "直接生成",
                "开发",
                "实现",
                "搭建",
                "填充",
                "补全",
            )
        ) or "生成" in goal
        if "plan_page" in tools and "confirm_plan" not in tools and wants_generate:
            return "confirm_plan"
        if "confirm_plan" in tools and "generate_page" not in tools and wants_generate:
            return "generate_page"
        if "generate_page" in tools:
            return "final"
        if "plan_page" in tools and not any(
            word in goal for word in ("修改", "重新规划", "补充", "调整", "重做")
        ):
            return "final"
        if not observations and any(
            word in goal for word in ("先检索", "先查", "先看", "先分析")
        ):
            return "search_knowledge"
        if (
            any(
                word in goal
                for word in (
                    "规划",
                    "生成",
                    "设计",
                    "做一个",
                    "搭建",
                    "开发",
                    "实现",
                    "填充",
                    "补全",
                    "页面方案",
                    "新建",
                    "创建",
                )
            )
            and "plan_page" not in tools
        ):
            return "plan_page"
        if any(word in goal for word in ("有哪些组件", "组件列表", "可用组件")):
            return "list_components"
        if any(word in goal for word in ("指标定义", "指标口径", "有哪些指标", "指标列表")):
            return "list_metrics"
        return None

    @staticmethod
    def _should_continue(state: AgentState) -> str:
        if state.get("error"):
            return "end"
        action = state.get("action", "")
        if action == "final" or action not in AgentGraph.TOOLS:
            return "end"
        if state.get("iteration", 0) >= state.get("max_iterations", 4):
            return "end"
        return "act"

    async def _act(self, state: AgentState) -> AgentState:
        action = state.get("action", "")
        if action == "get_page":
            return await self._call(
                state,
                tool="get_page",
                call=lambda: self._client.get_page(
                    state["page_id"] or "", state["authorization"]
                ),
                summarize=self._summarize_page,
            )
        if action == "search_knowledge":
            return await self._call(
                state,
                tool="search_knowledge",
                call=lambda: self._client.search_knowledge(
                    state["goal"], state["authorization"], page=1, page_size=5
                ),
                summarize=self._summarize_search,
            )
        if action == "list_components":
            return await self._call(
                state,
                tool="list_components",
                call=lambda: self._client.list_components(
                    state["authorization"], keyword=state["goal"], page=1, page_size=20
                ),
                summarize=self._summarize_components,
            )
        if action == "list_metrics":
            return await self._call(
                state,
                tool="list_metrics",
                call=lambda: self._client.list_metrics(
                    state["authorization"], page=1, page_size=50
                ),
                summarize=self._summarize_metrics,
            )
        if action == "confirm_plan":
            plan = self._latest_plan(state)
            if plan is None:
                return {"error": "confirm_plan 缺少 Plan", "iteration": state.get("iteration", 0) + 1}
            plan_id, plan_json = plan
            return await self._call(
                state,
                tool="confirm_plan",
                call=lambda: self._client.confirm_plan(
                    plan_id, plan_json, state["authorization"]
                ),
                summarize=self._summarize_confirm,
                retries=1,
            )
        if action == "generate_page":
            generate_plan_id: str | None = self._latest_plan_id(state)
            if not generate_plan_id:
                return {"error": "generate_page 缺少 planId", "iteration": state.get("iteration", 0) + 1}
            return await self._call(
                state,
                tool="generate_page",
                call=lambda: self._client.generate_page(
                    generate_plan_id,
                    state["authorization"],
                    page_id=state.get("page_id"),
                    page_schema=self._latest_page_schema(state),
                ),
                summarize=self._summarize_generate,
            )
        if action == "modify_page":
            base = state.get("base_schema") or self._latest_page_schema(state)
            if not isinstance(base, dict):
                return {"error": "modify_page 缺少当前页面 Schema", "iteration": state.get("iteration", 0) + 1}
            return await self._call(
                state,
                tool="modify_page",
                call=lambda: self._client.modify_page(
                    state["goal"],
                    base,
                    state["authorization"],
                    page_id=state.get("page_id"),
                ),
                summarize=lambda data: self._summarize_modify(data, base),
                retries=1,
            )
        return await self._call(
            state,
            tool="plan_page",
            call=lambda: self._client.plan_page(
                state["goal"], state["authorization"], page_id=state.get("page_id")
            ),
            summarize=self._summarize_plan,
            retries=1,
        )

    @staticmethod
    def _latest_plan(state: AgentState) -> tuple[str, dict[str, Any]] | None:
        for item in reversed(state.get("observations", [])):
            if item.get("tool") == "plan_page":
                result = item.get("result")
                if not isinstance(result, dict) or not result.get("planId"):
                    continue
                plan = result.get("plan")
                if isinstance(plan, dict):
                    return str(result["planId"]), plan
        return None

    @staticmethod
    def _latest_plan_id(state: AgentState) -> str | None:
        plan = AgentGraph._latest_plan(state)
        return plan[0] if plan else None

    async def _call(
        self,
        state: AgentState,
        tool: str,
        call: Callable[[], Awaitable[dict[str, Any]]],
        summarize: Callable[[dict[str, Any]], dict[str, Any]],
        retries: int = 0,
    ) -> AgentState:
        started = time.perf_counter()
        iteration = state.get("iteration", 0) + 1
        attempts = 0
        data: dict[str, Any] | None = None
        while True:
            attempts += 1
            try:
                data = await call()
                break
            except JavaToolError as exc:
                can_retry = attempts <= retries and _is_transient(exc)
                if not can_retry:
                    return {
                        "error": f"{exc.code}: {exc.message}",
                        "iteration": iteration,
                        "steps": [
                            *state.get("steps", []),
                            {
                                "index": len(state.get("steps", [])) + 1,
                                "tool": tool,
                                "status": "failed",
                                "detail": f"尝试 {attempts} 次",
                                "latency_ms": int((time.perf_counter() - started) * 1000),
                            },
                        ],
                    }
        if data is None:
            raise RuntimeError("tool call produced no data")
        summary = summarize(data)
        return {
            "result": summary,
            "iteration": iteration,
            "observations": [
                *state.get("observations", []),
                {"tool": tool, "result": summary},
            ],
            "steps": [
                *state.get("steps", []),
                {
                    "index": len(state.get("steps", [])) + 1,
                    "tool": tool,
                    "status": "succeeded",
                    "detail": f"重试 {attempts - 1} 次后成功" if attempts > 1 else None,
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                },
            ],
        }

    @staticmethod
    def _final_answer(state: AgentState) -> str:
        if state.get("final_answer"):
            return str(state["final_answer"])
        result = state.get("result")
        if isinstance(result, dict):
            if result.get("planId"):
                return f"已完成规划，planId={result['planId']}"
            if isinstance(result.get("schema"), dict):
                return describe_schema(result)
            if result.get("citations"):
                return f"检索完成，返回 {len(result['citations'])} 条引用"
        error = state.get("error")
        if error:
            return f"执行失败：{error}"
        return "已完成"

    @staticmethod
    def _summarize_page(data: dict[str, Any]) -> dict[str, Any]:
        return {
            "pageId": data.get("pageId"),
            "pageName": data.get("pageName"),
            "moduleId": data.get("moduleId"),
            "version": data.get("version"),
            "elementCount": len(data.get("elements") or []),
            "schema": data,
        }

    @staticmethod
    def _latest_page_schema(state: AgentState) -> dict[str, Any] | None:
        base = state.get("base_schema")
        if isinstance(base, dict) and base.get("elements"):
            return base
        for item in reversed(state.get("observations", [])):
            if item.get("tool") == "get_page":
                result = item.get("result")
                if isinstance(result, dict) and isinstance(result.get("schema"), dict):
                    return cast(dict[str, Any], result["schema"])
        return base if isinstance(base, dict) else None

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
            "plan": data.get("plan"),
        }

    @staticmethod
    def _summarize_confirm(data: dict[str, Any]) -> dict[str, Any]:
        return {"planId": data.get("planId"), "status": data.get("status")}

    @staticmethod
    def _summarize_generate(data: dict[str, Any]) -> dict[str, Any]:
        raw_schema = data.get("schema")
        schema = normalize_dotted_keys(raw_schema) if isinstance(raw_schema, dict) else {}
        validation = data.get("validation") or {}
        elements = schema.get("elements") if isinstance(schema, dict) else None
        return {
            "validated": data.get("validated"),
            "repairRounds": data.get("repairRounds"),
            "truncated": data.get("truncated"),
            "elementCount": len(elements) if isinstance(elements, list) else 0,
            "errorCount": len(validation.get("errors") or []) if isinstance(validation, dict) else 0,
            "warningCount": len(validation.get("warnings") or []) if isinstance(validation, dict) else 0,
            "schema": schema,
        }

    @staticmethod
    def _summarize_modify(
        data: dict[str, Any], before: dict[str, Any]
    ) -> dict[str, Any]:
        summary = AgentGraph._summarize_generate(data)
        summary["diff"] = build_schema_diff(before, summary.get("schema"))
        return summary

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
