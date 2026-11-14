from typing import Any

import httpx


class JavaToolError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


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
        self._client = http_client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def search_knowledge(
        self, query: str, authorization: str, page: int = 1, page_size: int = 12
    ) -> dict[str, Any]:
        payload = {"query": query, "page": page, "pageSize": page_size}
        data = await self._post("/api/knowledge/search", payload, authorization)
        return data if isinstance(data, dict) else {"list": data}

    async def get_page(self, page_id: str, authorization: str) -> dict[str, Any]:
        data = await self._get("/api/pages/detail", {"id": page_id}, authorization)
        return data if isinstance(data, dict) else {"pageId": page_id}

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

    async def plan_page(
        self,
        goal: str,
        authorization: str,
        page_id: str | None = None,
        module_id: str | None = None,
    ) -> dict[str, Any]:
        context: dict[str, Any] = {}
        if page_id:
            context["pageId"] = page_id
        if module_id:
            context["moduleId"] = module_id
        payload = {"message": goal, "context": context}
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
        try:
            response = await self._client.request(
                method, path, headers=headers,
                timeout=httpx.Timeout(timeout_seconds) if timeout_seconds else None,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise JavaToolError(5000, f"Java 工具调用失败: {exc}") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise JavaToolError(5000, "Java 工具返回非 JSON") from exc
        code = body.get("code") if isinstance(body, dict) else None
        if code != 0:
            message = body.get("message", "Java 工具调用失败") if isinstance(body, dict) else "Java 工具调用失败"
            raise JavaToolError(int(code) if isinstance(code, int) else 5000, str(message))
        return body.get("data")
