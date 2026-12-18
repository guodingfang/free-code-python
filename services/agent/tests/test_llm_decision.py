from free_agent.clients.llm import LlmClient


def test_parse_decision_keeps_query_for_list_materials() -> None:
    parsed = LlmClient._parse_decision(
        '{"action":"list_materials","query":"天气","answer":""}'
    )

    assert parsed == {
        "action": "list_materials",
        "answer": "",
        "query": "天气",
    }


def test_parse_decision_rejects_unknown_action() -> None:
    assert LlmClient._parse_decision('{"action":"delete_everything"}') is None
