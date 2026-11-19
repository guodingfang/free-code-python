import httpx
import pytest

from free_agent.clients.java import JavaToolClient, JavaToolError


@pytest.mark.asyncio
async def test_search_forwards_authorization_and_unwraps_r() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer user-token"
        assert request.url.path == "/api/knowledge/search"
        return httpx.Response(200, json={"code": 0, "data": {"list": [{"id": "1"}], "total": 1}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)

    data = await client.search_knowledge("营收", "Bearer user-token")

    assert data["total"] == 1
    assert data["list"][0]["id"] == "1"
    await client.aclose()


@pytest.mark.asyncio
async def test_java_business_error_is_raised() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 1003, "message": "无权限"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://java")
    client = JavaToolClient("http://java", http_client=http)

    with pytest.raises(JavaToolError) as exc:
        await client.get_page("1", "Bearer user-token")

    assert exc.value.code == 1003
    await client.aclose()
