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


def top_block_names(schema: dict[str, Any], limit: int = 6) -> list[str]:
    """Names of the page's top-level blocks.

    Generated schemas wrap everything in one PageContainer, so the readable
    structure lives one level down; fall back to the flat list when absent.

    Models often leave ``name`` empty and put the human label in
    ``config.props.title`` instead; without that fallback every block reads as
    its component type ("CardPro, CardPro, CardPro"), which tells the user nothing.
    """
    elements = schema.get("elements")
    root = elements[0] if isinstance(elements, list) and elements else None
    children: list[Any] = []
    if isinstance(root, dict) and isinstance(root.get("elements"), list):
        children = root["elements"]
    if not children and isinstance(elements, list):
        children = elements

    names: list[str] = []
    for child in children:
        if not isinstance(child, dict):
            continue
        label = _block_label(child)
        if label:
            names.append(label)
        if len(names) >= limit:
            break
    return names


def _block_label(element: dict[str, Any]) -> str | None:
    """Best human label for one block: name > title/label/text prop > type."""
    name = element.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    props = (element.get("config") or {}).get("props")
    if isinstance(props, dict):
        for key in ("title", "label", "text"):
            value = props.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    element_type = element.get("type")
    if isinstance(element_type, str) and element_type.strip():
        return element_type.strip()
    return None