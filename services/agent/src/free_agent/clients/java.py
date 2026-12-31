import contextlib
import contextvars
import json
import time
from collections.abc import Iterator
from typing import Any

import httpx

from free_agent.agent.progress import emit_progress

# 上游追踪头：把「一次 Agent 运行」与「free-ai 的若干次生成」对应起来。
#
# 为什么必须有：编辑器里的 AI 助手只拿得到 Agent 的 runId，拿不到 free-ai 的
# assistantMessageId。没有这根线，「用户到底采不采用这次生成」就永远挂不回
# free-ai 的质量指标 —— 而采用率是唯一能回答"生成质量行不行"的信号。
#
# free-ai 侧（UserContextInterceptor → TraceContext）把它写进
# ai_gen_metrics.traceId；前端上报采用时回传同一个 runId 即可精确命中。
TRACE_HEADER = "X-Trace-Id"

# 规则注入开关：与 free-ai 的 LessonContext 对齐。
#
# 为什么必须从 Agent 传下去，而不是让 free-ai 自己决定：
# 「同一批题跑开 / 关两臂」要证明的是"规则有没有用"。如果 free-ai 侧自己决定注入，
# Agent 这一层就无法构造干净的两臂 —— 而 ReAct 的 generate/modify 正是真实流量入口。
LESSON_HEADER = "X-Lessons"

# 与 trace id 同构：每次运行的上下文，用 ContextVar 按 task 隔离。
# 挂在 client 实例上会在并发 run 之间串（用户 A 关掉规则不该影响用户 B）。
_LESSON_MODE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "free_agent_lesson_mode", default=None
)

# 为什么用 ContextVar 而不是给每个方法加 trace_id 参数：
#   1. 追踪 id 是**每次运行的上下文**，不是每次调用的入参——和 free-ai 侧用
#      ThreadLocal（TraceContext）是同一个设计，两侧对齐才好理解；
#   2. 并发跑多个 run 时，ContextVar 天然按 task 隔离；挂在 client 实例上会串。
#   3. 方法签名不动，任何调用方（含测试替身）都不用跟着改。
_TRACE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "free_agent_trace_id", default=None
)


@contextlib.contextmanager
def trace_scope(run_id: str | None) -> Iterator[None]:
    """在本次运行期间设置追踪 id；退出时恢复原值（支持嵌套）。"""
    token = _TRACE_ID.set(run_id or None)
    try:
        yield
    finally:
        _TRACE_ID.reset(token)


def current_trace_id() -> str | None:
    return _TRACE_ID.get()


@contextlib.contextmanager
def lesson_scope(mode: str | None) -> Iterator[None]:
    """在本次运行期间设置规则注入模式；退出时恢复原值（支持嵌套）。"""
    token = _LESSON_MODE.set(mode or None)
    try:
        yield
    finally:
        _LESSON_MODE.reset(token)


def current_lesson_mode() -> str | None:
    return _LESSON_MODE.get()


def _lesson_header() -> dict[str, str]:
    """规则开关请求头。

    与 trace id 同样的纪律：没有值时**不发**这个头，而不是发空串 ——
    空串在 free-ai 侧会被当成"打错的值"而回落成 auto，语义含糊。
    """
    mode = current_lesson_mode()
    return {LESSON_HEADER: mode} if mode else {}


class JavaToolError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _SseProgress:
    """把 free-ai 的 reasoning / delta 聚合成**节流**的进度事件。

    Agent 只取 SSE 最后的 done 结果，生成期间界面没有任何反馈。这里把上游的
    reasoning / delta 按时间节流（默认 0.5s 一次）转成 ``tool.progress``，
    供 ``/api/agent/stream`` 实时发给前端。只保留各阶段累计字符数与末尾一小段预览，
    不保存全文 —— 进度事件本身不能和生成内容一样大。
    """

    FLUSH_INTERVAL_SECONDS = 0.5
    PREVIEW_CHARS = 160

    def __init__(self, tool: str) -> None:
        self._tool = tool
        self._started = time.monotonic()
        # 第一次 add 就应发出一条，不要在首个半秒里全是静默
        self._last_emit = -1.0e9
        self._reasoning_chars = 0
        self._content_chars = 0
        self._tail: dict[str, str] = {"reasoning": "", "content": ""}
        self._phase = "content"

    def add(self, event: str, text: str) -> None:
        if not text:
            return
        phase = "reasoning" if event == "reasoning" else "content"
        if phase == "reasoning":
            self._reasoning_chars += len(text)
        else:
            self._content_chars += len(text)
        self._phase = phase
        self._tail[phase] = (self._tail[phase] + text)[-self.PREVIEW_CHARS:]
        now = time.monotonic()
        if now - self._last_emit < self.FLUSH_INTERVAL_SECONDS:
            return
        self._last_emit = now
        emit_progress(
            {
                "type": "tool.progress",
                "tool": self._tool,
                "phase": self._phase,
                "reasoningChars": self._reasoning_chars,
                "contentChars": self._content_chars,
                "elapsedMs": int((now - self._started) * 1000),
                "preview": self._tail[self._phase],
            }
        )


class JavaToolClient:
    """Thin client for Java tool APIs.

    Python never connects to business databases. The caller's Authorization header is
    forwarded so Java remains the authority for authentication and ACL.
    """

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = http_client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def create_page(
        self,
        name: str,
        description: str | None,
        authorization: str,
        *,
        module_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name}
        if description:
            payload["description"] = description
        if module_id:
            payload["moduleId"] = module_id
        data = await self._post("/api/pages/create", payload, authorization)
        return data if isinstance(data, dict) else {"id": data}

    async def publish_page(
        self, page_id: str, env: str, authorization: str
    ) -> dict[str, Any]:
        data = await self._post(
            "/api/pages/publish", {"id": page_id, "env": env}, authorization
        )
        return data if isinstance(data, dict) else {"id": page_id}
    async def update_page(
        self, page_id: str, schema: dict[str, Any], authorization: str
    ) -> dict[str, Any]:
        payload = {"id": page_id, "schema": schema}
        data = await self._post("/api/pages/update", payload, authorization)
        return data if isinstance(data, dict) else {"id": page_id}
    async def search_knowledge(
        self, query: str, authorization: str, page: int = 1, page_size: int = 12
    ) -> dict[str, Any]:
        payload = {"query": query, "page": page, "pageSize": page_size}
        data = await self._post("/api/knowledge/search", payload, authorization)
        return data if isinstance(data, dict) else {"list": data}

    async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
        data = await self._get("/api/pages/detail", {"id": page_id}, authorization)
        return data if isinstance(data, dict) else {"pageId": page_id}

    async def get_image_detail(
        self, image_id: str, authorization: str
    ) -> dict[str, Any] | None:
        """取参考图元数据（free-ai `AiImageVO`）。

        图片过期 / 已删除 / free-ai 不可用都返回 None，由调用方降级成「只存 id」——
        拼一张历史消息的展示信息，不值得让整轮 run 失败。
        """
        try:
            data = await self._get(
                "/api/ai/images/detail", {"id": image_id}, authorization
            )
        except JavaToolError as exc:
            if exc.code in (1100, 1002) or exc.code == 5000:
                return None
            raise
        return data if isinstance(data, dict) else None

    async def list_components(
        self, authorization: str, keyword: str | None = None, page: int = 1, page_size: int = 50
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"page": page, "pageSize": page_size}
        if keyword:
            payload["keyword"] = keyword
        data = await self._post("/api/knowledge/components/list", payload, authorization)
        return data if isinstance(data, dict) else {"list": data}

    async def list_metrics(
        self, authorization: str, page: int = 1, page_size: int = 50
    ) -> dict[str, Any]:
        payload = {"page": page, "pageSize": page_size}
        data = await self._post("/api/knowledge/metrics/list", payload, authorization)
        return data if isinstance(data, dict) else {"list": data}

    async def list_materials(
        self,
        authorization: str,
        keyword: str | None = None,
        module_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """查平台物料库（图片 / 图标 / JSON）。只读，用于选素材或回答「有哪些物料」。"""
        payload: dict[str, Any] = {"page": page, "pageSize": page_size}
        if keyword:
            payload["keyword"] = keyword
        if module_id:
            payload["moduleId"] = module_id
        data = await self._post("/api/materials/list", payload, authorization)
        return data if isinstance(data, dict) else {"list": data}

    async def confirm_plan(
        self, plan_id: str, plan: dict[str, Any], authorization: str
    ) -> dict[str, Any]:
        payload = {"planId": plan_id, "plan": plan}
        data = await self._post(
            "/api/ai/page/plan/confirm", payload, authorization, timeout_seconds=30
        )
        return data if isinstance(data, dict) else {"status": data}
    async def generate_page(
        self,
        plan_id: str,
        authorization: str,
        page_id: str | None = None,
        page_schema: dict[str, Any] | None = None,
        module_id: str | None = None,
        message: str | None = None,
        timeout_seconds: float = 240.0,
        image_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"planId": plan_id}
        if page_id:
            payload["pageId"] = page_id
        if page_schema:
            payload["pageSchema"] = page_schema
        if module_id:
            payload["moduleId"] = module_id
        if message:
            payload["message"] = message
        if image_ids:
            payload["imageIds"] = list(image_ids)
        headers = self._sse_headers(authorization)
        async with self._client.stream(
            "POST",
            "/api/ai/page/generate",
            json=payload,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds),
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", errors="replace")
                raise JavaToolError(5000, f"page/generate HTTP {response.status_code}: {body[:200]}")
            event = ""
            data_lines: list[str] = []
            progress = _SseProgress("generate_page")
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif not line.strip() and event:
                    data = self._sse_data(data_lines)
                    if event in ("reasoning", "delta"):
                        # 上游思考/内容增量只用于进度提示；最终结果仍以 done 为准
                        progress.add(event, str(data.get("content") or ""))
                        event = ""
                        data_lines = []
                        continue
                    if event == "error":
                        raise JavaToolError(1200, str(data.get("message", "页面生成失败")))
                    if event == "done":
                        result = data.get("result")
                        return result if isinstance(result, dict) else {"result": result}
                    event = ""
                    data_lines = []
            raise JavaToolError(1200, "page/generate 未返回 done 事件")

    async def modify_page(
        self,
        goal: str,
        page_schema: dict[str, Any],
        authorization: str,
        page_id: str | None = None,
        module_id: str | None = None,
        timeout_seconds: float = 240.0,
        image_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "scene": "page_modify",
            "message": goal,
            "context": {"pageSchema": page_schema},
        }
        if page_id:
            payload["pageId"] = page_id
        if module_id:
            payload["context"]["moduleId"] = module_id
        if image_ids:
            payload["imageIds"] = list(image_ids)
        headers = self._sse_headers(authorization)
        async with self._client.stream(
            "POST",
            "/api/ai/chat/stream",
            json=payload,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds),
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", errors="replace")
                raise JavaToolError(5000, f"page/modify HTTP {response.status_code}: {body[:200]}")
            event = ""
            data_lines: list[str] = []
            progress = _SseProgress("modify_page")
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif not line.strip() and event:
                    data = self._sse_data(data_lines)
                    if event in ("reasoning", "delta"):
                        # 上游思考/内容增量只用于进度提示；最终结果仍以 done 为准
                        progress.add(event, str(data.get("content") or ""))
                        event = ""
                        data_lines = []
                        continue
                    if event == "error":
                        raise JavaToolError(1200, str(data.get("message", "页面修改失败")))
                    if event == "done":
                        result = data.get("result")
                        return result if isinstance(result, dict) else {"result": result}
                    event = ""
                    data_lines = []
            raise JavaToolError(1200, "page/modify 未返回 done 事件")

    @staticmethod
    def _dns_hint(exc: httpx.HTTPError) -> str:
        """主机名解析失败时补一句可执行的排查提示。

        `http://free-gateway:8080` 是 Docker 内部服务名，在宿主机上必然解析不到；
        这类失败最常见的原因是 `.env` 没被加载（`java_base_url` 用了默认值）。
        """
        text = str(exc)
        dns_markers = (
            "getaddrinfo failed",  # Windows
            "Name or service not known",  # Linux
            "nodename nor servname",  # macOS
            "Temporary failure in name resolution",
        )
        if not any(marker in text for marker in dns_markers):
            return ""
        return (
            "；主机名无法解析。若在宿主机（非容器）运行，请把 "
            "FREE_AGENT_JAVA_BASE_URL 设为 http://127.0.0.1:8080，"
            "并确认 .env 已加载（默认读仓库根的 .env，也可用 FREE_AGENT_ENV_FILE 指定）"
        )

    @staticmethod
    def _sse_data(lines: list[str]) -> dict[str, Any]:
        try:
            data = json.loads("\n".join(lines))
            return data if isinstance(data, dict) else {"data": data}
        except ValueError:
            return {}
    async def plan_page(
        self,
        goal: str,
        authorization: str,
        page_id: str | None = None,
        module_id: str | None = None,
        image_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        context: dict[str, Any] = {}
        if page_id:
            context["pageId"] = page_id
        if module_id:
            context["moduleId"] = module_id
        payload = {"message": goal, "context": context}
        if image_ids:
            payload["imageIds"] = list(image_ids)
        data = await self._post(
            "/api/ai/page/plan", payload, authorization, timeout_seconds=150
        )
        return data if isinstance(data, dict) else {"plan": data}

    async def _post(
        self, path: str, payload: dict[str, Any], authorization: str,
        timeout_seconds: float | None = None,
    ) -> Any:
        return await self._request(
            "POST", path, authorization, json=payload, timeout_seconds=timeout_seconds
        )

    async def _get(self, path: str, params: dict[str, Any], authorization: str) -> Any:
        return await self._request("GET", path, authorization, params=params)

    @staticmethod
    def _sse_headers(authorization: str) -> dict[str, str]:
        """SSE 请求头；追踪 id 为空时**不发**这个头，而不是发空值。

        发空值会在 free-ai 日志里刷出一堆 `X-Trace-Id:` 空行，排查时误导人。
        """
        headers = {"Authorization": authorization, "Content-Type": "application/json"}
        trace_id = current_trace_id()
        if trace_id:
            headers[TRACE_HEADER] = trace_id
        headers.update(_lesson_header())
        return headers

    async def repair_page(
        self,
        page_schema: dict[str, Any],
        error_summary: str,
        authorization: str,
        page_id: str | None = None,
        module_id: str | None = None,
        timeout_seconds: float = 180.0,
    ) -> dict[str, Any]:
        """让 free-ai 修一遍当前 schema（复用既有的 page_repair 场景）。

        为什么走 /api/ai/chat/stream 而不是新开一个端点：page_repair 本来就是
        一个注册在册的页面场景，prompt、校验、自动修复预算都在那儿。
        新端点只会多一份要维护的入口，而两者行为必须一致 —— 一旦不一致，
        评测与线上就会测出不同的东西。
        """
        payload: dict[str, Any] = {
            "scene": "page_repair",
            "message": "只修复下列校验错误，输出完整 PageSchema：\n" + error_summary,
            "context": {"pageSchema": page_schema},
        }
        if page_id:
            payload["pageId"] = page_id
        if module_id:
            payload["context"]["moduleId"] = module_id
        headers = self._sse_headers(authorization)
        async with self._client.stream(
            "POST",
            "/api/ai/chat/stream",
            json=payload,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds),
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", errors="replace")
                raise JavaToolError(5000, f"page/repair HTTP {response.status_code}: {body[:200]}")
            event = ""
            data_lines: list[str] = []
            progress = _SseProgress("repair_page")
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif not line.strip() and event:
                    data = self._sse_data(data_lines)
                    if event in ("reasoning", "delta"):
                        # 上游思考/内容增量只用于进度提示；最终结果仍以 done 为准
                        progress.add(event, str(data.get("content") or ""))
                        event = ""
                        data_lines = []
                        continue
                    if event == "error":
                        raise JavaToolError(1200, str(data.get("message", "页面修复失败")))
                    if event == "done":
                        result = data.get("result")
                        return result if isinstance(result, dict) else {"result": result}
                    event = ""
                    data_lines = []
            raise JavaToolError(1200, "page/repair 未返回 done 事件")

    async def active_lessons(
        self, authorization: str, layer: str = "reason"
    ) -> list[dict[str, Any]]:
        """拉取某一层当前生效的规则。

        为什么由 Agent 自己取：ReAct 的决策是一次**独立的** LLM 调用，
        它根本看不到 free-ai 的 prompt。free-ai 侧注入的是"生成页面"那一步，
        想让"选哪个动作"也变聪明，规则必须在这里拼进决策消息。

        失败一律返回空列表：规则是增强，不该让整个 run 因为取不到规则而失败。
        """
        try:
            data = await self._get(
                "/api/ai/quality/lessons/active",
                {"layer": layer},
                authorization=authorization,
            )
        except (JavaToolError, httpx.HTTPError):
            return []
        lessons = data.get("lessons") if isinstance(data, dict) else None
        if not isinstance(lessons, list):
            return []
        return [item for item in lessons if isinstance(item, dict) and item.get("text")]

    async def _request(
        self,
        method: str,
        path: str,
        authorization: str,
        **kwargs: Any,
    ) -> Any:
        if not authorization:
            raise JavaToolError(1002, "缺少 Authorization")
        timeout_seconds = kwargs.pop("timeout_seconds", None)
        headers = {"Authorization": authorization}
        trace_id = current_trace_id()
        if trace_id:
            headers[TRACE_HEADER] = trace_id
        headers.update(_lesson_header())
        # Name the call in every error: "5000: Java 工具调用失败" alone gave no way to
        # tell which downstream service misbehaved.
        where = f"{method} {path}"
        try:
            response = await self._client.request(
                method, path, headers=headers,
                timeout=httpx.Timeout(timeout_seconds) if timeout_seconds else None,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            # 报错必须带上实际请求的 base_url：只写 "Java 工具调用失败" 时，
            # getaddrinfo 这类「主机名解析不到」的问题根本看不出是在连哪个地址。
            raise JavaToolError(
                5000,
                f"Java 工具调用失败（{where} → {self._base_url}）: {exc}"
                f"{self._dns_hint(exc)}",
            ) from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise JavaToolError(
                5000, f"Java 工具返回非 JSON（{where}，status={response.status_code}）"
            ) from exc
        code = body.get("code") if isinstance(body, dict) else None
        if code != 0:
            default = f"Java 工具调用失败（{where}，code={code}，无错误信息）"
            message = body.get("message") or default if isinstance(body, dict) else default
            raise JavaToolError(int(code) if isinstance(code, int) else 5000, str(message))
        return body.get("data")
