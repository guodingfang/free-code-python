import json
from typing import Any, ClassVar

import httpx


class LlmClient:
    """Minimal OpenAI-compatible router client.

    It only chooses an action; all business tools and permissions remain in Java.
    Missing configuration disables routing and falls back to deterministic behavior.
    """

    ACTIONS: ClassVar[set[str]] = {"get_page", "search_knowledge", "list_components", "list_metrics", "plan_page"}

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

    async def route(self, goal: str) -> str | None:
        if not self.enabled:
            return None
        payload = {
            "model": self._model,
            "temperature": 0,
            "max_tokens": 64,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是工具路由器。只返回 JSON：{\"action\":\"...\"}。"
                        "可选 action：get_page, search_knowledge, list_components, list_metrics。"
                        "用户给了页面上下文时选 get_page；查资料选 search_knowledge；"
                        "问组件选 list_components；问指标定义选 list_metrics；要生成/规划页面选 plan_page。"
                    ),
                },
                {"role": "user", "content": goal},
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
            return self._parse_action(content)
        except Exception:  # noqa: BLE001 - router failure must fall back
            return None
        finally:
            if self._client is None:
                await client.aclose()

    @staticmethod
    def _parse_action(content: str | None) -> str | None:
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
        action = data.get("action") if isinstance(data, dict) else None
        return action if action in LlmClient.ACTIONS else None

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
