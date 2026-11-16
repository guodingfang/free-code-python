from typing import Any


def build_schema_diff(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> dict[str, Any]:
    old_map = _elements(before)
    new_map = _elements(after)
    added = [_describe(new_map[key]) for key in sorted(new_map.keys() - old_map.keys())]
    removed = [_describe(old_map[key]) for key in sorted(old_map.keys() - new_map.keys())]
    modified = [
        _describe(new_map[key])
        for key in sorted(new_map.keys() & old_map.keys())
        if _canonical(old_map[key]) != _canonical(new_map[key])
    ]
    return {"added": added, "removed": removed, "modified": modified}


def _elements(schema: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {}
    elements_map = schema.get("elementsMap")
    if isinstance(elements_map, dict) and elements_map:
        return {str(key): value for key, value in elements_map.items() if isinstance(value, dict)}
    result: dict[str, Any] = {}
    stack = list(schema.get("elements") or [])
    while stack:
        item = stack.pop()
        if not isinstance(item, dict):
            continue
        identifier = item.get("id")
        if identifier:
            result[str(identifier)] = item
        children = item.get("elements")
        if isinstance(children, list):
            stack.extend(children)
    return result


def _describe(element: Any) -> dict[str, Any]:
    if not isinstance(element, dict):
        return {"id": None, "type": None, "name": None}
    return {
        "id": element.get("id"),
        "type": element.get("type"),
        "name": element.get("name"),
    }


def _canonical(element: Any) -> str:
    import json

    return json.dumps(element, ensure_ascii=False, sort_keys=True)
