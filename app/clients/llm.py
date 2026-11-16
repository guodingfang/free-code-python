import json
from typing import Any, ClassVar

import httpx


class LlmClient:
    """Minimal OpenAI-compatible ReAct decision client.

    The LLM only chooses the next read-only action; Java remains the authority for
    permissions and data. Missing configuration disables the loop.
    """

    ACTIONS: ClassVar[set[str]] = {
        "get_page",
        "search_knowledge",
        "list_components",
        "list_metrics",
        "plan_page",
        "confirm_plan",
        "generate_page",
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
        self, goal: str, observations: list[dict[str, Any]], history: str = ""
    ) -> dict[str, str] | None:
        if not self.enabled:
            return None
        payload = {
            "model": self._model,
            "temperature": 0,
            "max_tokens": 256,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是只读 ReAct 规划器。根据目标和已观察结果，选择下一步。"
                        "只返回 JSON，不要解释。"
                        '格式：{"action":"...","answer":"..."}。'
                        "可选 action：get_page, search_knowledge, list_components, "
                        "list_metrics, plan_page, generate_page, final。"
                        "信息足够或已完成时 action=final，并在 answer 给出简要结论。"
                        "不要请求写页面、发布、删除或访问外部网站。"
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"目标：{goal}\n"
                        f"历史：{history[:4000]}\n"
                        f"已观察：{json.dumps(observations, ensure_ascii=False)[:6000]}"
                    ),
                },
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

    async def route(self, goal: str) -> str | None:
        decision = await self.next_action(goal, [])
        if not decision:
            return None
        action = decision.get("action")
        return action if action and action != "final" else None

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
        }

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
