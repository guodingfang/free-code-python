import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar, TypedDict, cast

from langgraph.graph import END, START, StateGraph

from free_agent.agent.diff import build_schema_diff
from free_agent.agent.progress import emit_progress
from free_agent.agent.schema import normalize_dotted_keys, top_block_names
from free_agent.clients.java import JavaToolClient, JavaToolError, lesson_scope, trace_scope
from free_agent.clients.llm import LlmClient


class AgentState(TypedDict, total=False):
    goal: str
    page_id: str | None
    module_id: str | None
    authorization: str
    # 本轮运行的 id（= AgentRun.id）。作为 X-Trace-Id 透传给 free-ai：
    # 前端只拿得到这个值，靠它才能把「用户采没采用」挂回那次生成的质量指标。
    run_id: str
    history: str
    base_schema: dict[str, Any] | None
    mode: str
    # 参考图 id：只在真正调 Java 生成/规划时透传；
    # ReAct 决策的 LLM 调用不带图（每轮 2k tokens × N 轮不可接受）
    image_ids: list[str]
    action: str
    # list_materials 的可选检索词（由决策 LLM 给出）；不影响其它动作
    query: str
    wants_page: bool
    steps: list[dict[str, Any]]
    result: dict[str, Any] | None
    observations: list[dict[str, Any]]
    iteration: int
    max_iterations: int
    # 决策层的规则（来自 free-ai 的 ai_gen_lessons，layer=reason）。
    # 决策是一次独立 LLM 调用，看不到 free-ai 的 prompt，所以必须在这里带上。
    lessons: list[str]
    # 本轮是否已经尝试过修复：修复只做一次，否则"修不好"会变成无限循环。
    repair_attempted: bool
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


def _image_kwargs(state: AgentState) -> dict[str, Any]:
    """参考图只在有图时才作为 kwarg 传。

    无图时不传这个参数，调用签名与加图之前完全一致 —— 这样既保证老行为零变化，
    也不会让所有测试替身都跟着改签名。
    """
    ids = state.get("image_ids") or []
    return {"image_ids": list(ids)} if ids else {}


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

    # Every tool is parameterised by the same goal, so a second call cannot return
    # anything new — it only costs tokens and time. Seen tools are never repeated
    # (enforced in `_advance_phase`, which refuses an action already in observations).
    TOOLS: ClassVar[set[str]] = {
        "get_page",
        "search_knowledge",
        "list_components",
        "list_metrics",
        "list_materials",
        "plan_page",
        "confirm_plan",
        "generate_page",
        "modify_page",
        # 修复：生成出来的页面没过校验时，唯一能真正"改好它"的动作。
        # 没有它，ReAct 只能看着 errorCount 变大然后 final —— 观察到了问题却没有出口。
        "repair_page",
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

    async def stream(
        self,
        goal: str,
        page_id: str | None,
        authorization: str,
        history: str = "",
        base_schema: dict[str, Any] | None = None,
        mode: str = "auto",
        module_id: str | None = None,
        image_ids: list[str] | None = None,
        run_id: str = "",
        lesson_mode: str = "auto",
    ) -> AsyncIterator[AgentState]:
        # 追踪 id 用 ContextVar 而不是逐层传参：它是**每次运行的上下文**，
        # 和 free-ai 侧的 ThreadLocal（TraceContext）是同一个设计。
        # 并发跑多个 run 时 ContextVar 按 task 隔离，挂在 client 实例上会串。
        with trace_scope(run_id), lesson_scope(lesson_mode):
            lessons = await self._load_lessons(authorization, lesson_mode)
            async for state in self._graph.astream(
                {
                    "goal": goal,
                    "page_id": page_id,
                    "module_id": module_id,
                    "authorization": authorization,
                    "run_id": run_id,
                    "history": history,
                    "base_schema": base_schema,
                    "mode": mode,
                    "image_ids": list(image_ids or ()),
                    "steps": [],
                    "observations": [],
                    "result": None,
                    "iteration": 0,
                    "max_iterations": self._max_iterations,
                    "lessons": lessons,
                    "repair_attempted": False,
                    "final_answer": None,
                    "error": None,
                },
                stream_mode="values",
            ):
                yield cast(AgentState, state)

    async def _load_lessons(self, authorization: str, lesson_mode: str) -> list[str]:
        """取决策层规则；关掉或取不到时返回空列表。

        失败静默：规则是增强，不该让整个 run 因为"没取到规则"而失败。
        """
        if lesson_mode == "off":
            return []
        try:
            items = await self._client.active_lessons(authorization, layer="reason")
        except Exception:  # noqa: BLE001 - 增强信息，任何异常都降级
            return []
        return [str(item["text"]) for item in items if item.get("text")][:5]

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
        """Pick the next action.

        Order matters: deterministic guards first, then the caller explicit
        `mode`, then the LLM.

        Keyword tables were removed on purpose: they can only enumerate wording
        (例如“帮我做一个页面”不在任何词表里), never generalise, and the separate
        tables silently disagreed with each other.
        """
        if state.get("error"):
            return {"action": "final", "final_answer": self._final_answer(state)}
        iteration = state.get("iteration", 0)
        if iteration >= state.get("max_iterations", self._max_iterations):
            return {"action": "final", "final_answer": self._final_answer(state)}
        if state.get("page_id") and iteration == 0 and not state.get("base_schema"):
            return {"action": "get_page"}

        forced = self._forced_action(state)
        if forced == "final":
            return {"action": "final", "final_answer": self._final_answer(state)}
        if forced:
            return {"action": forced}

        # Once the model has decided the user wants a page, finish the chain
        # deterministically instead of asking again (a second call could waver
        # and strand the run at "planned but not generated").
        page_follow_up = self._page_continuation(state)
        if page_follow_up == "final":
            return {"action": "final", "final_answer": self._final_answer(state)}
        if page_follow_up:
            return {"action": page_follow_up}

        if self._llm is not None and self._llm.enabled:
            decision = await self._llm.next_action(
                state["goal"],
                state.get("observations", []),
                state.get("history", ""),
                state.get("lessons", []),
            )
            if decision:
                action = str(decision.get("action") or "")
                if action == "final":
                    return {
                        "action": "final",
                        "final_answer": decision.get("answer") or self._final_answer(state),
                    }
                planned = self._advance_phase(state, action)
                if planned:
                    update: AgentState = {"action": planned}
                    if action == "generate_page":
                        update["wants_page"] = True
                    if action == "list_materials":
                        update["query"] = str(decision.get("query") or "")
                    return update
                # 模型选了一个"现在做不了"的动作（已经做过 / 前置没满足）。
                # 过去这里是**静默丢弃**：直接掉到兜底分支，steps 里什么也不留。
                # 后果是这个最重要的信号（模型反复要同一个动作）永远挖不到，
                # 于是"模型爱重复调 list_metrics"这类问题只能靠人肉看日志发现。
                skipped = {
                    "index": len(state.get("steps", [])) + 1,
                    "tool": action,
                    "status": "skipped",
                    "detail": "已执行过或前置未满足",
                    "latency_ms": 0,
                }
                fallback = self._fallback_action(state)
                return {**fallback, "steps": [*state.get("steps", []), skipped]}

        return self._fallback_action(state)

    def _page_continuation(self, state: AgentState) -> str | None:
        """Drive plan → confirm → generate (→ repair) once ``wants_page`` is set."""
        if not state.get("wants_page"):
            return None
        tools = {item.get("tool") for item in state.get("observations", [])}
        if "generate_page" in tools:
            # auto 模式没有强制动作，走到这里；判断与 _forced_action 共用一处实现。
            return self._repair_or_final(state)
        if "plan_page" not in tools:
            return "plan_page"
        if "confirm_plan" not in tools:
            return "confirm_plan"
        return "generate_page"

    @staticmethod
    def _needs_repair(state: AgentState) -> bool:
        """最近一次生成是否需要修复：校验未通过 / 有错误 / 页面是空壳。"""
        for item in reversed(state.get("observations", [])):
            if item.get("tool") not in ("generate_page", "modify_page"):
                continue
            result = item.get("result")
            if not isinstance(result, dict):
                return False
            if result.get("validated") is False:
                return True
            error_count = result.get("errorCount")
            if isinstance(error_count, int) and error_count > 0:
                return True
            schema = result.get("schema")
            return not isinstance(schema, dict) or not schema.get("elements")
        return False

    def _forced_action(self, state: AgentState) -> str | None:
        """Only explicit caller intent is forced; nothing is inferred from wording."""
        tools = {item.get("tool") for item in state.get("observations", [])}
        mode = state.get("mode", "auto")

        if mode == "modify":
            if "modify_page" in tools:
                return self._repair_or_final(state)
            return "modify_page"

        if mode == "create":
            if "plan_page" not in tools:
                return "plan_page"
            if "generate_page" in tools:
                return self._repair_or_final(state)
            if "confirm_plan" not in tools:
                return "confirm_plan"
            return "generate_page"

        return None

    @staticmethod
    def _repair_or_final(state: AgentState) -> str:
        """生成/修改完了：需要修复且还没修过 → 修一次；否则收尾。

        这条判断放在 `_forced_action` 里，而不是只放在 `_page_continuation`：
        `mode=create` / `mode=modify` 走的是「强制动作」分支，它在页面续跑分支**之前**
        被求值；只在后者里加判断，等于这两个模式永远拿不到修复机会 —— 而它们
        恰恰是调用方最常用的两条路径。
        """
        tools = {item.get("tool") for item in state.get("observations", [])}
        if "repair_page" in tools:
            return "final"
        if not AgentGraph._needs_repair(state) or state.get("repair_attempted"):
            return "final"
        # 空 schema（没有 elements）不修复：没有可修的正文，让"结果为空"那条
        # 既有失败路径去兜底。硬修只会把一次真实的"什么都没生成出来"包装成
        # 一次"修复失败"，反而更难排查。
        return "repair_page" if AgentGraph._latest_page_schema(state) else "final"

    @staticmethod
    def _advance_phase(state: AgentState, action: str) -> str | None:
        """Keep the plan → confirm → generate chain legal.

        The LLM may ask for a page before the plan is confirmed; free-ai rejects
        that, so we insert ``confirm_plan`` instead of failing the run. Actions
        that already ran are never repeated — an indecisive model used to call
        list_metrics four times in a row until the iteration cap.
        """
        tools = {item.get("tool") for item in state.get("observations", [])}
        if action in tools:
            return None
        if action == "get_page":
            # Never call it without an id: the Java side returns
            # "1001: 缺少必需参数: 'id'" and the whole run dies on a turn that
            # simply had no page context (e.g. a bare "继续").
            return "get_page" if state.get("page_id") else None
        if action == "generate_page":
            if "plan_page" in tools and "confirm_plan" not in tools:
                return "confirm_plan"
            if "plan_page" not in tools:
                return None
            return "generate_page"
        if action == "confirm_plan":
            return "confirm_plan" if "plan_page" in tools else None
        if action == "modify_page":
            return "modify_page" if state.get("base_schema") or state.get("page_id") else None
        if action in AgentGraph.TOOLS:
            return action
        return None

    def _fallback_action(self, state: AgentState) -> AgentState:
        """Degraded path when the LLM is not configured.

        Without a model we cannot infer intent, so we only do one safe read and
        stop — never generate a page from a guess.
        """
        if not state.get("steps"):
            return {"action": "search_knowledge"}
        return {"action": "final", "final_answer": self._final_answer(state)}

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
            # Hard guard: calling the tool with an empty id produces a Java param
            # error ("1001 缺少必需参数: 'id'") that aborts the run for a reason the
            # user cannot act on. Skip the step instead of inventing a new status.
            page_id = state.get("page_id")
            if not page_id:
                return {"iteration": state.get("iteration", 0) + 1}
            return await self._call(
                state,
                tool="get_page",
                call=lambda: self._client.get_page(page_id, state["authorization"]),
                summarize=self._summarize_page,
                retries=1,
            )
        if action == "search_knowledge":
            return await self._call(
                state,
                tool="search_knowledge",
                call=lambda: self._client.search_knowledge(
                    state["goal"], state["authorization"], page=1, page_size=5
                ),
                summarize=self._summarize_search,
                # Read-only and idempotent: a transient downstream blip (service
                # restarting, 500 with no body) must not kill the whole run.
                retries=1,
            )
        if action == "list_components":
            return await self._call(
                state,
                tool="list_components",
                # Never pass the goal as a keyword filter: "系统里有哪些组件" is not a
                # component name, so everything gets filtered out and the answer
                # becomes a confident "there are no components" (55 existed).
                call=lambda: self._client.list_components(
                    state["authorization"], page=1, page_size=100
                ),
                summarize=self._summarize_components,
                retries=1,
            )
        if action == "list_metrics":
            return await self._call(
                state,
                tool="list_metrics",
                call=lambda: self._client.list_metrics(
                    state["authorization"], page=1, page_size=50
                ),
                summarize=self._summarize_metrics,
                retries=1,
            )
        if action == "list_materials":
            keyword = state.get("query") or None
            return await self._call(
                state,
                tool="list_materials",
                call=lambda: self._client.list_materials(
                    state["authorization"], keyword=keyword,
                    module_id=state.get("module_id"), page=1, page_size=50
                ),
                summarize=self._summarize_materials,
                retries=1,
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
            extra = _image_kwargs(state)
            return await self._call(
                state,
                tool="generate_page",
                call=lambda: self._client.generate_page(
                    generate_plan_id,
                    state["authorization"],
                    page_id=state.get("page_id"),
                    page_schema=self._latest_page_schema(state),
                    module_id=state.get("module_id"),
                    **extra,
                ),
                summarize=self._summarize_generate,
            )
        if action == "modify_page":
            base = state.get("base_schema") or self._latest_page_schema(state)
            if not isinstance(base, dict):
                return {"error": "modify_page 缺少当前页面 Schema", "iteration": state.get("iteration", 0) + 1}
            extra = _image_kwargs(state)
            return await self._call(
                state,
                tool="modify_page",
                call=lambda: self._client.modify_page(
                    state["goal"],
                    base,
                    state["authorization"],
                    page_id=state.get("page_id"),
                    module_id=state.get("module_id"),
                    **extra,
                ),
                summarize=lambda data: self._summarize_modify(data, base),
                retries=1,
            )
        if action == "repair_page":
            # 变量名与 modify_page 分支刻意不同：同名变量在 lambda 里闭包捕获，
            # 二次赋值会让 mypy 把类型重新放宽成 `dict | None`，进而报假错。
            repair_base = self._latest_page_schema(state)
            if not isinstance(repair_base, dict):
                return {"error": "repair_page 缺少当前页面 Schema",
                        "iteration": state.get("iteration", 0) + 1}
            summary = self._error_summary(state)
            outcome = await self._call(
                state,
                tool="repair_page",
                call=lambda: self._client.repair_page(
                    repair_base, summary, state["authorization"],
                    page_id=state.get("page_id"), module_id=state.get("module_id")
                ),
                summarize=self._summarize_repair,
                retries=0,
            )
            # 只修一次：置位之后 _page_continuation 会走到 final。
            # 没有这个标记，"修不好"会变成"生成→修复→再判断需要修复"的死循环。
            return {**outcome, "repair_attempted": True}
        extra = _image_kwargs(state)
        return await self._call(
            state,
            tool="plan_page",
            call=lambda: self._client.plan_page(
                state["goal"], state["authorization"], page_id=state.get("page_id"),
                module_id=state.get("module_id"), **extra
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
        # 工具开始前先告诉前端「正在做什么」：规划/生成一跑就是 20~160s，
        # 没有这一条的话 run.started 之后就是长时间静默（只有 15s 一次的 ping）。
        emit_progress(
            {
                "type": "step.started",
                "tool": tool,
                "index": len(state.get("steps", [])) + 1,
            }
        )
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
            "topLevelElementCount": len(data.get("elements") or []),
            "schema": data,
        }

    @staticmethod
    def _latest_page_schema(state: AgentState) -> dict[str, Any] | None:
        base = state.get("base_schema")
        if isinstance(base, dict) and base.get("elements"):
            return base
        # 依次回退：读到的页面 → 刚生成/刚修改出来的页面。
        # 「刚生成出来的 schema」必须算数：修复(repiar_page)要修的正是它，
        # 而全新生成时既没有 base_schema 也没有 get_page 观测 ——
        # 只看前两者会让"修复"永远报「缺少当前页面 Schema」。
        for item in reversed(state.get("observations", [])):
            if item.get("tool") not in ("get_page", "generate_page", "modify_page", "repair_page"):
                continue
            result = item.get("result")
            if not isinstance(result, dict):
                continue
            schema = result.get("schema")
            if isinstance(schema, dict) and schema.get("elements"):
                return cast(dict[str, Any], schema)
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
    def _error_summary(state: AgentState) -> str:
        """把最近一次生成的校验错误压成几行，喂给修复场景。

        只取 code / path / message 三个字段：完整 validation 里还有大量
        对修复无用的元数据，原样传进去只会挤占修复的输入预算。
        """
        for item in reversed(state.get("observations", [])):
            if item.get("tool") not in ("generate_page", "modify_page"):
                continue
            result = item.get("result")
            if not isinstance(result, dict):
                break
            validation = result.get("validation")
            errors = (validation or {}).get("errors") if isinstance(validation, dict) else None
            if not isinstance(errors, list) or not errors:
                break
            lines: list[str] = []
            for error in errors[:20]:
                if not isinstance(error, dict):
                    continue
                code = error.get("code") or "-"
                path = error.get("path") or "-"
                message = error.get("message") or ""
                lines.append(f"- {code} {path} {message}".rstrip())
            if lines:
                return "\n".join(lines)
        return "- 页面结构校验未通过，请按 PageSchema 规范修正后输出完整页面"

    @staticmethod
    def _summarize_repair(data: dict[str, Any]) -> dict[str, Any]:
        """修复结果与生成结果同一套摘要，便于「修好了没有」直接对比。"""
        return AgentGraph._summarize_generate(data)

    @staticmethod
    def _summarize_generate(data: dict[str, Any]) -> dict[str, Any]:
        raw_schema = data.get("schema")
        schema = normalize_dotted_keys(raw_schema) if isinstance(raw_schema, dict) else {}
        validation = data.get("validation")
        elements = schema.get("elements") if isinstance(schema, dict) else None
        summary: dict[str, Any] = {
            "repairRounds": data.get("repairRounds"),
            "truncated": data.get("truncated"),
            # Top-level only: generated pages wrap everything in one PageContainer.
            "topLevelElementCount": len(elements) if isinstance(elements, list) else 0,
            "schema": schema,
        }
        if isinstance(validation, dict):
            # Counters only make sense when the validator actually ran; keeping them
            # unconditionally made unvalidated results look validated.
            summary["validated"] = data.get("validated")
            summary["errorCount"] = len(validation.get("errors") or [])
            summary["warningCount"] = len(validation.get("warnings") or [])
            summary["validation"] = validation
        return summary

    @staticmethod
    def _summarize_modify(
        data: dict[str, Any], before: dict[str, Any]
    ) -> dict[str, Any]:
        summary = AgentGraph._summarize_generate(data)
        schema = summary.get("schema")
        if isinstance(schema, dict):
            AgentGraph._carry_over_layout_fields(schema, before)
        summary["diff"] = build_schema_diff(before, summary.get("schema"))
        return summary

    # 这些顶层字段描述的是页面外壳，局部修改不该由模型负责重写。
    LAYOUT_FIELDS: ClassVar[tuple[str, ...]] = ("overlays", "styleSetIds")

    @staticmethod
    def _carry_over_layout_fields(schema: dict[str, Any], before: dict[str, Any]) -> None:
        """Keep 弹框层 / 页面级样式集 from the base schema when the model drops them.

        These fields are large nested structures the model was never asked to edit;
        a single omission silently deletes every dialog on the page. Carrying them
        over from the base schema makes modify deterministic instead of lucky.
        An explicit empty list from the model is kept as-is (the user may have
        deleted the layers on purpose).
        """
        if not isinstance(before, dict):
            return
        for field in AgentGraph.LAYOUT_FIELDS:
            if field not in schema and field in before:
                schema[field] = before[field]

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

    @staticmethod
    def _summarize_materials(data: dict[str, Any]) -> dict[str, Any]:
        items = data.get("list") or []
        return {
            "total": data.get("total"),
            "returned": len(items),
            "items": [
                {
                    "name": item.get("name"),
                    "type": item.get("type"),
                    "url": item.get("url"),
                    "tags": item.get("tags") or [],
                }
                for item in items[:20]
                if isinstance(item, dict)
            ],
        }
