"""Page text snapshots (page_snapshots table) for change detection."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .storage import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS page_snapshots (
    url TEXT NOT NULL, hash TEXT NOT NULL, text TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_page_snap ON page_snapshots(url, ts);
CREATE TABLE IF NOT EXISTS page_checks (
    url TEXT PRIMARY KEY, ts TEXT NOT NULL, status TEXT NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS page_reads (
    url TEXT NOT NULL, ts TEXT NOT NULL, substantive INTEGER NOT NULL, verdict TEXT NOT NULL, read_at TEXT NOT NULL,
    PRIMARY KEY (url, ts)
);
"""


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PageSnapshots:
    """Stores the latest known text of watched pages in the Store's SQLite DB."""

    def __init__(self, store: Store | sqlite3.Connection):
        self.conn = store.conn if isinstance(store, Store) else store
        self.conn.executescript(SCHEMA)

    def latest(self, url: str) -> tuple[str, str] | None:
        """Return (hash, text) of the most recent snapshot, or None."""
        row = self.conn.execute(
            "SELECT hash, text FROM page_snapshots WHERE url=? ORDER BY ts DESC, rowid DESC LIMIT 1",
            (url,),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def save(self, url: str, text: str, ts: datetime | None = None) -> str:
        h = text_hash(text)
        ts = (ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self.conn:
            self.conn.execute(
                "INSERT INTO page_snapshots VALUES (?,?,?,?)", (url, h, text, ts.isoformat())
            )
        return h

    # ── reading a change: one verdict per snapshot (keyed by the snapshot's ts), stored apart from the
    # snapshot so a failed read is retried on the next run instead of being lost ──
    def unread_changes(self, url: str, since: datetime, limit: int = 3) -> list[dict[str, Any]]:
        """Snapshots saved since `since` that replaced an older one and have no verdict yet, newest first.
        Each: {ts, hash, old, new, seen_before} — seen_before = the page went back to a text it showed earlier."""
        rows = self.conn.execute(
            "SELECT hash, text, ts FROM page_snapshots WHERE url=? ORDER BY ts, rowid", (url,)).fetchall()
        read = {r[0] for r in self.conn.execute("SELECT ts FROM page_reads WHERE url=?", (url,))}
        cutoff = since.astimezone(timezone.utc).isoformat()
        out = []
        for i in range(len(rows) - 1, 0, -1):
            h, text, ts = rows[i]
            if ts < cutoff or len(out) >= limit:
                break
            if ts in read:
                continue
            out.append({"ts": ts, "hash": h, "old": rows[i - 1][1], "new": text,
                        "seen_before": any(r[0] == h for r in rows[: i - 1])})
        return out

    def save_read(self, url: str, ts: str, verdict: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO page_reads VALUES (?,?,?,?,?)",
                              (url, ts, int(bool(verdict.get("substantive"))),
                               json.dumps(verdict, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))

    def reads(self, url: str, limit: int = 20) -> list[dict[str, Any]]:
        """Verdicts for a page, newest change first."""
        rows = self.conn.execute(
            "SELECT ts, verdict FROM page_reads WHERE url=? ORDER BY ts DESC LIMIT ?", (url, limit)).fetchall()
        return [json.loads(r[1]) | {"ts": r[0]} for r in rows]

    def record_check(self, url: str, status: str, error: str | None = None) -> None:
        """Remember when a page was last checked and how it went (ok / changed / error)."""
        ts = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO page_checks VALUES (?,?,?,?)", (url, ts, status, error))
