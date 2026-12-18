import json
from typing import Any, ClassVar

import httpx

SYSTEM_PROMPT = """你是页面构建 Agent 的决策器：根据用户目标和已执行步骤，选择下一步动作。
只返回 JSON，不要解释，格式 {"action":"<动作>","answer":"<可选，final 时的简要结论>"}。

可用动作（按用途描述，不要靠字面匹配）：
- get_page：读取当前页面 Schema。需要基于现有页面工作时使用。
- search_knowledge：检索需求文档与指标口径。目标涉及业务定义、字段含义、展示约定时使用。
- list_components：查询可用组件目录，用于确认组件是否存在。
- list_metrics：查询指标定义清单（code/名称/单位）。
- list_materials：查询平台物料库（图片 / 图标 / JSON）。需要选素材或回答「有哪些素材」时用；
  可在 JSON 里额外返回 `query`（如 {"action":"list_materials","query":"天气"}），不传则按目标文本检索。
- plan_page：为「新建或重做整页」产出结构化规划。只有确实要产出页面时才用。
- confirm_plan：确认已有规划。生成页面前必须先确认。
- generate_page：按已确认规划生成整页 PageSchema。仅当用户需要一个可用页面时使用。
- modify_page：在当前页面上做局部修改（改样式/文字、增删组件）。需要已有页面 Schema。
- repair_page：页面生成出来后没过结构校验时，按校验错误修一遍。只在校验失败时用，一次即可。
- final：结束。信息已足够、或已产出结果时使用。

判断原则：
1. 用户只是想了解信息（有哪些指标、口径是什么、有哪些组件）→ 用查询类动作，然后 final，不要生成页面。
2. 用户要一个页面、或要改版重做 → plan_page，随后 confirm_plan、generate_page。
3. 用户要在现有页面上做局部调整 → modify_page。
4. 已观察里已有该动作的结果时，不要重复调用同一个动作。
5. 已生成或已修改出 Schema 后，用 final 收尾。
6. 不要请求写页面、发布、删除、访问外部网站。"""


class LlmClient:
    """Minimal OpenAI-compatible ReAct decision client.

    The LLM chooses the next action; Java remains the authority for permissions
    and data. Missing configuration disables the loop.
    """

    ACTIONS: ClassVar[set[str]] = {
        "get_page",
        "search_knowledge",
        "list_components",
        "list_metrics",
        "list_materials",
        "plan_page",
        "confirm_plan",
        "generate_page",
        "modify_page",
        "repair_page",
        "final",
    }

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
        timeout_seconds: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._client = http_client

    @property
    def enabled(self) -> bool:
        return bool(self._base_url and self._model)

    async def next_action(
        self,
        goal: str,
        observations: list[dict[str, Any]],
        history: str = "",
        lessons: list[str] | None = None,
    ) -> dict[str, str] | None:
        if not self.enabled:
            return None
        content = (
            f"目标：{goal}\n"
            f"历史：{history[:4000]}\n"
            f"已执行：{_observed_tools(observations)}\n"
            f"已观察：{json.dumps(observations, ensure_ascii=False)[:6000]}"
        )
        # 学到的动作规则：只在有内容时追加，**没有时消息与之前逐字节一致**。
        # 位置放在最后、紧贴输出，模型对它的服从度最高；
        # 标题里写明"不是新需求"，否则模型会去"实现"这些约束而不是遵守它们。
        if lessons:
            content += "\n\n[本平台历史踩坑（动作选择约定，必须遵守；不是新的用户需求）]\n"
            content += "\n".join(f"- {line}" for line in lessons if line)
        payload = {
            "model": self._model,
            "temperature": 0,
            "max_tokens": 256,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        client = self._client or httpx.AsyncClient(timeout=30.0)
        try:
            response = await client.post(
                f"{self._base_url}/chat/completions", json=payload, headers=headers
            )
            response.raise_for_status()
            body: dict[str, Any] = response.json()
            content = body["choices"][0]["message"]["content"]
            return self._parse_decision(content)
        except Exception:  # noqa: BLE001 - loop must fall back
            return None
        finally:
            if self._client is None:
                await client.aclose()

    @staticmethod
    def _parse_decision(content: str | None) -> dict[str, str] | None:
        if not content:
            return None
        text = content.strip()
        if text.startswith("```"):
            text = text.strip("`")
            text = text.removeprefix("json")
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        action = data.get("action")
        if action not in LlmClient.ACTIONS:
            return None
        return {
            "action": str(action),
            "answer": str(data.get("answer") or ""),
            "query": str(data.get("query") or ""),
        }

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()


def _observed_tools(observations: list[dict[str, Any]]) -> str:
    """Explicit "already done" list so the model does not repeat a tool.

    Without this the loop used to call list_metrics four times in a row.
    """
    seen: list[str] = []
    for item in observations:
        if not isinstance(item, dict):
            continue
        tool = item.get("tool")
        if isinstance(tool, str) and tool not in seen:
            seen.append(tool)
    return ", ".join(seen) if seen else "（无）"
