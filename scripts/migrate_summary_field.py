"""Rename the summary field ``elementCount`` to ``topLevelElementCount`` in stored Agent state.

Why: the old name made the value look like a total element count, while it is only
the number of top-level elements (generated pages wrap everything in one
PageContainer). Renaming it in the data means clients do not need a compatibility
fallback.

Scope: Agent state only (Redis), never business data.

  - free-agent:run:*                      result.elementCount  / result.agent.summary.elementCount
  - free-agent:conversation:*:messages    message.summary.elementCount

The script is idempotent, keeps each key's TTL, and reports what it would change
unless ``--apply`` is passed.

Usage:
  python scripts/migrate_summary_field.py              # dry run
  python scripts/migrate_summary_field.py --apply      # write changes
"""

from __future__ import annotations

import argparse
import json
import os

import redis

OLD = "elementCount"
NEW = "topLevelElementCount"

RUN_PATTERN = "free-agent:run:*"
MESSAGE_PATTERN = "free-agent:conversation:*:messages"


def rename_in_summary(holder: dict) -> bool:
    """Move ``elementCount`` to ``topLevelElementCount`` inside a summary dict."""
    if not isinstance(holder, dict) or OLD not in holder:
        return False
    # Keep the newer value if both exist; never let a stale rename overwrite it.
    if NEW not in holder:
        holder[NEW] = holder[OLD]
    del holder[OLD]
    return True


def migrate_run(raw: str) -> str | None:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    changed = False
    result = data.get("result")
    if isinstance(result, dict):
        if rename_in_summary(result):
            changed = True
        agent = result.get("agent")
        if isinstance(agent, dict) and rename_in_summary(agent.get("summary")):
            changed = True
    return json.dumps(data, ensure_ascii=False) if changed else None


def migrate_message(raw: str) -> str | None:
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(message, dict):
        return None
    return (
        json.dumps(message, ensure_ascii=False)
        if rename_in_summary(message.get("summary"))
        else None
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write changes")
    parser.add_argument(
        "--redis-url",
        default=os.getenv("FREE_AGENT_REDIS_URL", "redis://127.0.0.1:6379/0"),
    )
    args = parser.parse_args()

    client = redis.from_url(args.redis_url, decode_responses=True)  # type: ignore[no-untyped-call]

    run_scanned = run_changed = 0
    for key in client.scan_iter(RUN_PATTERN, count=500):
        run_scanned += 1
        raw = client.get(key)
        if not raw:
            continue
        updated = migrate_run(raw)
        if updated is None:
            continue
        run_changed += 1
        if args.apply:
            # keepttl keeps the 30-day expiry; a plain SET would make it permanent.
            client.set(key, updated, keepttl=True)

    msg_keys = msg_scanned = msg_changed = 0
    for key in client.scan_iter(MESSAGE_PATTERN, count=500):
        msg_keys += 1
        items = client.lrange(key, 0, -1)
        if not items:
            continue
        msg_scanned += len(items)
        updated_items = []
        changed_this_key = 0
        for raw in items:
            updated = migrate_message(raw)
            if updated is None:
                updated_items.append(raw)
            else:
                changed_this_key += 1
                updated_items.append(updated)
        msg_changed += changed_this_key
        if args.apply and changed_this_key:
            # Rewrite the whole list atomically so readers never see a half-migrated one.
            ttl = client.ttl(key)
            pipe = client.pipeline()
            pipe.delete(key)
            pipe.rpush(key, *updated_items)
            if ttl and ttl > 0:
                pipe.expire(key, ttl)
            pipe.execute()

    mode = "APPLIED" if args.apply else "DRY RUN"
    print(f"[{mode}] runs:      scanned={run_scanned} changed={run_changed}")
    print(f"[{mode}] msg lists: scanned={msg_keys} lists / {msg_scanned} messages")
    print(f"[{mode}] messages:  changed={msg_changed}")
    if not args.apply:
        print("re-run with --apply to write these changes")


if __name__ == "__main__":
    main()
