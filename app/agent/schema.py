from typing import Any


def normalize_dotted_keys(value: Any) -> Any:
    """Expand dotted map keys into nested objects.

    PageSchema may contain keys like ``formItem.name``. MongoDB rejects field
    names containing dots, and the frontend expects nested objects. This keeps
    the generated draft saveable without changing leaf values.
    """
    if isinstance(value, list):
        return [normalize_dotted_keys(item) for item in value]
    if not isinstance(value, dict):
        return value

    result: dict[str, Any] = {}
    for key, item in value.items():
        normalized = normalize_dotted_keys(item)
        if not isinstance(key, str) or "." not in key:
            result[key] = _merge(result.get(key), normalized)
            continue
        parts = key.split(".")
        cursor = result
        for part in parts[:-1]:
            existing = cursor.get(part)
            if not isinstance(existing, dict):
                existing = {}
                cursor[part] = existing
            cursor = existing
        last = parts[-1]
        cursor[last] = _merge(cursor.get(last), normalized)
    return result


def _merge(current: Any, incoming: Any) -> Any:
    if isinstance(current, dict) and isinstance(incoming, dict):
        merged = dict(current)
        for key, value in incoming.items():
            merged[key] = _merge(merged.get(key), value)
        return merged
    return incoming
