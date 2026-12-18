"""SQLite persistence (stdlib sqlite3)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Card, RawItem, ScoreBreakdown

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_items (
    source TEXT NOT NULL, external_id TEXT NOT NULL, layer TEXT NOT NULL,
    url TEXT NOT NULL, title TEXT NOT NULL, text TEXT, author TEXT,
    published_at TEXT NOT NULL, fetched_at TEXT NOT NULL, metrics TEXT,
    UNIQUE(source, external_id)
);
CREATE TABLE IF NOT EXISTS metric_snapshots (
    key TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL, ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap ON metric_snapshots(key, metric, ts);
CREATE TABLE IF NOT EXISTS cards (
    event_id TEXT NOT NULL, lens TEXT NOT NULL, score REAL NOT NULL,
    breakdown TEXT NOT NULL, markdown TEXT NOT NULL,
    created_at TEXT NOT NULL, review_due TEXT NOT NULL, reviewed INTEGER DEFAULT 0,
    UNIQUE(event_id, lens)
);
"""


def _ts(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")  # web UI reads while a run writes
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # raw items
    def upsert_items(self, items: list[RawItem]) -> int:
        """Insert or update items; returns number of previously unseen items."""
        new = 0
        with self.conn:
            for it in items:
                cur = self.conn.execute(
                    "SELECT 1 FROM raw_items WHERE source=? AND external_id=?",
                    (it.source, it.external_id),
                )
                if cur.fetchone() is None:
                    new += 1
                self.conn.execute(
                    """INSERT INTO raw_items VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(source, external_id) DO UPDATE SET
                    url=excluded.url, title=excluded.title, text=excluded.text,
                    author=excluded.author, fetched_at=excluded.fetched_at,
                    metrics=excluded.metrics""",
                    (it.source, it.external_id, it.layer, it.url, it.title, it.text,
                     it.author, _ts(it.published_at), _ts(it.fetched_at),
                     json.dumps(it.metrics, default=str)),
                )
        return new

    def items(self, since: datetime | None = None) -> list[RawItem]:
        sql, args = "SELECT * FROM raw_items", ()
        if since is not None:
            sql, args = sql + " WHERE published_at >= ?", (_ts(since),)
        rows = self.conn.execute(sql + " ORDER BY published_at", args).fetchall()
        return [
            RawItem(source=r["source"], layer=r["layer"], external_id=r["external_id"],
                    url=r["url"], title=r["title"], text=r["text"] or "", author=r["author"],
                    published_at=_dt(r["published_at"]), fetched_at=_dt(r["fetched_at"]),
                    metrics=json.loads(r["metrics"] or "{}"))
            for r in rows
        ]

    # metric snapshots
    def add_snapshot(self, key: str, metric: str, value: float, ts: datetime | None = None) -> None:
        ts = ts or datetime.now(timezone.utc)
        with self.conn:
            self.conn.execute(
                "INSERT INTO metric_snapshots VALUES (?,?,?,?)", (key, metric, float(value), _ts(ts))
            )

    def velocity(self, key: str, metric: str, hours: float = 24, now: datetime | None = None) -> float | None:
        """Per-day change of `metric` over the last `hours`; None if < 2 snapshots in window."""
        now = now or datetime.now(timezone.utc)
        rows = self.conn.execute(
            """SELECT value, ts FROM metric_snapshots
            WHERE key=? AND metric=? AND ts>=? AND ts<=? ORDER BY ts""",
            (key, metric, _ts(now - timedelta(hours=hours)), _ts(now)),
        ).fetchall()
        if len(rows) < 2:
            return None
        first, last = rows[0], rows[-1]
        days = (_dt(last["ts"]) - _dt(first["ts"])).total_seconds() / 86400
        if days <= 0:
            return None
        return (last["value"] - first["value"]) / days

    # cards
    def save_card(self, card: Card) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO cards (event_id, lens, score, breakdown, markdown, created_at, review_due)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(event_id, lens) DO UPDATE SET score=excluded.score,
                breakdown=excluded.breakdown, markdown=excluded.markdown""",
                (card.event_id, card.lens, card.score, card.breakdown.model_dump_json(),
                 card.markdown, _ts(card.created_at), _ts(card.review_due)),
            )

    def mark_reviewed(self, event_id: str, lens: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE cards SET reviewed=1 WHERE event_id=? AND lens=?", (event_id, lens)
            )

    def due_cards(self, now: datetime | None = None) -> list[Card]:
        now = now or datetime.now(timezone.utc)
        rows = self.conn.execute(
            "SELECT * FROM cards WHERE reviewed=0 AND review_due<=? ORDER BY review_due",
            (_ts(now),),
        ).fetchall()
        return [
            Card(event_id=r["event_id"], lens=r["lens"], score=r["score"],
                 breakdown=ScoreBreakdown.model_validate_json(r["breakdown"]),
                 markdown=r["markdown"], created_at=_dt(r["created_at"]),
                 review_due=_dt(r["review_due"]))
            for r in rows
        ]
