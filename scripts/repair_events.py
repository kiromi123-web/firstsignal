"""One-off repair after the event-key fixes of 2026-12-18 (normalize.ID_PARAMS, topics person names).

Stored events are only rewritten when the pipeline sees them again; events that fell out of the 48h
window keep whatever bad grouping they had. This deletes the ones that no longer stand:
  · URL events whose key no item maps to anymore (all YouTube videos shared "youtube.com/watch",
    all Baidu hot searches "m.baidu.com/s", all cninfo filings ".../disclosure/detail");
  · URL events in the scan window whose key gained an ?id= (the next run stores them under the new key);
  · topic events whose items all lie in the window but that re-clustering no longer produces
    ("topic:gpt-astra" is now part of "topic:gpt-6.3-astra");
  · topic events where under 10% of the items still name the topic ("topic:kling" was 62 HN/YouTube
    videos that came in with "Andreas Kling" through the YouTube key, and 2 real Kling posts).
Their LLM verdicts, briefs and reviews go with them; the next run rebuilds what is still in the window.

    python scripts/repair_events.py DB [--apply]
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

from firstsignal.normalize import canonical_key
from firstsignal.topics import _FAMILIES, topics_in

KNOWN = {fam for fam, _, _ in _FAMILIES}  # emergent topics (Skydive…) need their own table to match; left alone


def _names(topic: str, title: str) -> bool:
    return any(k == topic or k.startswith(topic + "-") or topic.startswith(k + "-") for k in topics_in(title))


def stale(conn: sqlite3.Connection, window_h: int = 48) -> list[tuple[str, str, str, int, str]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_h)).isoformat()
    out = []
    for eid, key, board, items_json, title in conn.execute(
            "SELECT id, canonical_key, board, items_json, title FROM events"):
        items = json.loads(items_json)
        if key.startswith("topic:"):
            if key[6:].split("-")[0] not in KNOWN:
                continue
            named = sum(_names(key[6:], i.get("title") or "") for i in items)
            if items and named / len(items) < 0.10:
                out.append((eid, key, board, len(items), f"{named} of {len(items)} items name the topic"))
            continue
        keys = {canonical_key(i["url"], (i.get("metrics") or {}).get("linked_url")) for i in items}
        if key.startswith(("mk:", "gh:", "hf:", "hn:")):
            continue
        if key in keys:
            continue
        if len(keys) >= 2:
            out.append((eid, key, board, len(items), f"items now map to {len(keys)} keys"))
        elif max(i["published_at"] for i in items) >= cutoff:  # re-keyed (gained ?id=); next run rebuilds it
            out.append((eid, key, board, len(items), f"re-keyed to {next(iter(keys))[:40]}"))
    return out


def absorbed(db: str, window_h: int = 48) -> list[tuple[str, str, str, int, str]]:
    """In-window topic events the current clustering no longer produces (same inputs as pipeline._run)."""
    from firstsignal import emergent, markets
    from firstsignal.cluster import cluster
    from firstsignal.storage import Store
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=window_h)
    store = Store(db)
    items = store.items(since=since)
    em = emergent.load_active(store, now)
    keys = {e.canonical_key for e in cluster([i for i in items if markets.board_of(i) == "tech"], emergent=em,
                                             context=[i for i in items if markets.board_of(i) in ("tech", "cn")])}
    out = []
    for eid, key, board, items_json in store.conn.execute(
            "SELECT id, canonical_key, board, items_json FROM events WHERE board='tech' AND canonical_key LIKE 'topic:%'"):
        its = json.loads(items_json)
        if key not in keys and its and min(i["published_at"] for i in its) >= since.isoformat():
            out.append((eid, key, board, len(its), "merged into another topic by re-clustering"))
    store.close()
    return out


def main(argv: list[str]) -> None:
    db, apply = argv[0], "--apply" in argv
    conn = sqlite3.connect(db)
    rows = stale(conn)
    seen = {r[0] for r in rows}
    rows += [r for r in absorbed(db) if r[0] not in seen]
    for eid, key, board, n, why in rows:
        print(f"{'DELETE' if apply else 'would delete'} {board:7} {eid} {key[:70]:70} {n:4} items · {why}")
    if apply and rows:
        ids = [r[0] for r in rows]
        q = ",".join("?" * len(ids))
        with conn:
            for table, col in (("events", "id"), ("cards", "event_id"), ("zh_titles", "event_id"),
                               ("launch_briefs", "event_id"), ("launch_reviews", "event_id")):
                try:
                    conn.execute(f"DELETE FROM {table} WHERE {col} IN ({q})", ids)
                except sqlite3.OperationalError:  # table not created on this install
                    pass
    print(f"{len(rows)} stale events{' deleted' if apply else ''}")


if __name__ == "__main__":
    main(sys.argv[1:])
