"""Persist scored events and pipeline runs (events / runs tables) for the web UI."""

from __future__ import annotations

import heapq
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from . import ranking
from .models import Event, ScoreBreakdown
from .redact import redact, redact_obj
from .storage import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, canonical_key TEXT NOT NULL, title TEXT NOT NULL,
    score REAL NOT NULL, barrier_type TEXT NOT NULL, breakdown_json TEXT NOT NULL,
    first_seen TEXT NOT NULL, first_source TEXT NOT NULL,
    layer_first_seen_json TEXT NOT NULL, items_json TEXT NOT NULL,
    llm_json TEXT, lens TEXT, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_score ON events(score);
CREATE TABLE IF NOT EXISTS zh_titles (
    event_id TEXT PRIMARY KEY, src_title TEXT NOT NULL, title_zh TEXT NOT NULL, gist_zh TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT NOT NULL, stats_json TEXT, error TEXT
);
"""


_SELECT = "SELECT e.*, z.src_title, z.title_zh, z.gist_zh FROM events e LEFT JOIN zh_titles z ON z.event_id = e.id"
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _iso(dt: datetime | None = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


class EventStore:
    """Thin layer over the Store connection; tables are created on first use."""

    def __init__(self, store: Store | sqlite3.Connection):
        self.conn = store.conn if isinstance(store, Store) else store
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(events)")}
        self._cols = cols
        if "board" not in cols:  # migration: boards added 2026-12
            self.conn.execute("ALTER TABLE events ADD COLUMN board TEXT NOT NULL DEFAULT 'tech'")
            self.conn.commit()
        if "merged_into" not in cols:  # migration 2026-12-20: posts absorbed by a topic/theme card
            self.conn.execute("ALTER TABLE events ADD COLUMN merged_into TEXT")
            self.conn.commit()

    # events
    def save_events(self, scored: list[tuple[Event, ScoreBreakdown]], lens: str,
                    now: datetime | None = None) -> int:
        ts = _iso(now)
        with self.conn:
            for ev, bd in scored:
                items = [it.model_dump(mode="json", include={"source", "layer", "url", "title", "author",
                                                             "published_at", "metrics"}) for it in ev.items]
                layers = {k: _iso(v) for k, v in ev.layer_first_seen.items()}
                self.conn.execute(
                    """INSERT INTO events (id, canonical_key, title, score, barrier_type, breakdown_json,
                    first_seen, first_source, layer_first_seen_json, items_json, lens, updated_at, board)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET canonical_key=excluded.canonical_key,
                    title=excluded.title, score=excluded.score, barrier_type=excluded.barrier_type,
                    breakdown_json=excluded.breakdown_json, first_seen=excluded.first_seen,
                    first_source=excluded.first_source, layer_first_seen_json=excluded.layer_first_seen_json,
                    items_json=excluded.items_json, lens=excluded.lens, updated_at=excluded.updated_at,
                    board=excluded.board, merged_into=NULL""",
                    (ev.id, ev.canonical_key, ev.title, bd.total, bd.barrier_type, bd.model_dump_json(),
                     _iso(ev.first_seen), ev.first_source, json.dumps(layers),
                     json.dumps(items, ensure_ascii=False, default=str), lens, ts, ev.board),
                )
        return len(scored)

    def mark_merged(self, events: list[Event], board: str, since: datetime) -> int:
        """Hide stored events whose every post now sits in one event of this run (merged_into = its id).

        Such an event was saved by an earlier run under another key: before its topic or theme formed, or
        before its post was re-keyed (an HN post whose link moved from a blog to a video). No run rewrites it
        once its posts live elsewhere. Nothing is deleted: the event keeps its verdict and stays reachable by
        id; a later run that produces it on its own again clears the mark (save_events).
        The other way round, an event hidden under a topic card of this run that no longer holds all of its
        posts (the theme rule got stricter) comes back."""
        owner = {it.url: ev.id for ev in events for it in ev.items}
        if not owner:
            return 0
        ids = {ev.id for ev in events}
        rows = self.conn.execute(
            "SELECT id, items_json FROM events WHERE board=? AND merged_into IS NULL AND canonical_key NOT LIKE 'topic:%'"
            " AND first_seen >= ?", (board, _iso(since))).fetchall()
        hits = []
        for eid, items_json in rows:
            urls = {i.get("url") for i in json.loads(items_json)}
            to = {owner.get(u) for u in urls}
            if eid not in ids and urls and len(to) == 1 and None not in to:
                hits.append((to.pop(), eid))
        topic_urls = {ev.id: {it.url for it in ev.items} for ev in events if ev.canonical_key.startswith("topic:")}
        released = [eid for eid, into, items_json in self.conn.execute(
            "SELECT id, merged_into, items_json FROM events WHERE board=? AND merged_into IN (SELECT value FROM json_each(?))",
            (board, json.dumps(sorted(topic_urls)))) if not {i.get("url") for i in json.loads(items_json)} <= topic_urls[into]]
        with self.conn:
            if hits:
                self.conn.executemany("UPDATE events SET merged_into=? WHERE id=?", hits)
            if released:
                self.conn.executemany("UPDATE events SET merged_into=NULL WHERE id=?", [(e,) for e in released])
        return len(hits)

    def get_llm(self, event_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT llm_json FROM events WHERE id=?", (event_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def set_llm(self, event_id: str, extra: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute("UPDATE events SET llm_json=? WHERE id=?",
                              (json.dumps(extra, ensure_ascii=False), event_id))

    # cheap Chinese titles for every event (independent of the LLM verdict budget)
    def missing_zh_titles(self, limit: int = 120) -> list[tuple[str, str, str]]:
        """(event_id, title, context) for non-Chinese events without a verdict headline or a translation."""
        rows = self.conn.execute(
            """SELECT e.id, e.title, e.items_json, e.llm_json FROM events e LEFT JOIN zh_titles z ON z.event_id=e.id
               WHERE e.merged_into IS NULL AND (z.event_id IS NULL OR z.src_title != e.title) ORDER BY e.score DESC""").fetchall()
        out = []
        for eid, title, items_json, llm_json in rows:
            if _CJK.search(title) or (llm_json and json.loads(llm_json).get("headline_zh")):
                continue
            items = json.loads(items_json)
            ctx = " / ".join(dict.fromkeys(i.get("title", "") for i in items[1:3] if i.get("title") != title))
            out.append((eid, title, ctx[:200]))
            if len(out) >= limit:
                break
        return out

    def set_zh_titles(self, rows: dict[str, tuple[str, str, str]]) -> None:
        """rows: event_id -> (source title, title_zh, gist_zh)."""
        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO zh_titles (event_id, src_title, title_zh, gist_zh, created_at) VALUES (?,?,?,?,?)",
                [(eid, src, tz, gz, _iso()) for eid, (src, tz, gz) in rows.items()])

    @staticmethod
    def _row(r: sqlite3.Row) -> dict[str, Any]:
        bd = json.loads(r["breakdown_json"])
        return {
            "id": r["id"], "canonical_key": r["canonical_key"], "title": r["title"],
            "score": r["score"], "barrier_type": r["barrier_type"],
            "components": bd.get("components", {}), "penalties": bd.get("penalties", {}),
            "reasons": bd.get("reasons", []), "hits": bd.get("hits", {}),
            "first_seen": r["first_seen"], "first_source": r["first_source"],
            "layer_first_seen": json.loads(r["layer_first_seen_json"]),
            "items": json.loads(r["items_json"]),
            "llm": json.loads(r["llm_json"]) if r["llm_json"] else None,
            "lens": r["lens"], "updated_at": r["updated_at"], "board": r["board"],
            "merged_into": r["merged_into"] if "merged_into" in r.keys() else None,
            "title_zh": r["title_zh"] if "title_zh" in r.keys() and r["src_title"] == r["title"] else None,
            "gist_zh": r["gist_zh"] if "gist_zh" in r.keys() and r["src_title"] == r["title"] else None,
        }

    def list_events(self, min_score: float | None = None, barrier_type: str | None = None,
                    source: str | None = None, q: str | None = None, limit: int = 200,
                    board: str | None = None, sort: str = "score",
                    now: datetime | None = None) -> list[dict[str, Any]]:
        """sort: "score" (stored score — briefs, reviews, picks, chat rely on it), "hot" (score with time
        decay, see ranking.py; the feed default) or "new" (first_seen). `limit` cuts after sorting.
        Every event carries `display_score` / `last_active`; `score` itself is never changed."""
        sql, args = _SELECT + " WHERE e.merged_into IS NULL", []
        if board:
            sql += " AND e.board = ?"
            args.append(board)
        if min_score is not None:
            sql += " AND e.score >= ?"
            args.append(min_score)
        if barrier_type:
            sql += " AND e.barrier_type = ?"
            args.append(barrier_type)
        sql += (" ORDER BY e.first_seen DESC, e.score DESC" if sort == "new"
                else " ORDER BY e.score DESC, e.first_seen DESC")
        now = now or datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        best: list[float] = []  # hot: min-heap of the `limit` best display scores so far
        for r in self.conn.execute(sql, args):
            # display <= score, so once the stored score can't beat the limit-th display score we're done
            if sort == "hot" and len(best) >= limit and r["score"] < best[0]:
                break
            ev = self._row(r)
            if source and source not in {it.get("source") for it in ev["items"]}:
                continue
            if q:
                hay = (ev["title"] + " " + (ev["title_zh"] or "") + " "
                       + " ".join(it.get("title", "") for it in ev["items"])).lower()
                if q.lower() not in hay:
                    continue
            out.append(ranking.annotate(ev, now))
            if sort == "hot":
                (heapq.heappush if len(best) < limit else heapq.heappushpop)(best, ev["display_score"])
            elif len(out) >= limit:
                break
        if sort == "hot":
            out.sort(key=lambda e: (e["display_score"], e["score"], e["first_seen"]), reverse=True)
        return out[:limit]

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        r = self.conn.execute(_SELECT + " WHERE e.id=?", (event_id,)).fetchone()
        return self._row(r) if r else None

    # runs
    def mark_interrupted(self) -> int:
        """Runs left 'running' by a killed process (deploy/restart) would show 扫描中 forever."""
        with self.conn:
            cur = self.conn.execute("UPDATE runs SET status='failed', finished_at=?, error='interrupted (restart)' "
                                    "WHERE status='running'", (_iso(),))
        return cur.rowcount

    def start_run(self, run_id: str | None = None) -> str:
        run_id = run_id or new_run_id()
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO runs (id, started_at, status) VALUES (?,?,?)",
                              (run_id, _iso(), "running"))
        return run_id

    def finish_run(self, run_id: str, stats: dict[str, Any] | None = None, error: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE runs SET finished_at=?, status=?, stats_json=?, error=? WHERE id=?",
                (_iso(), "failed" if error else "done",
                 json.dumps(redact_obj(stats), ensure_ascii=False, default=str) if stats is not None else None,
                 redact(error), run_id),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return self._run(r) if r else None

    def last_run(self, finished: bool = True) -> dict[str, Any] | None:
        where = "WHERE status='done'" if finished else ""
        r = self.conn.execute(f"SELECT * FROM runs {where} ORDER BY started_at DESC LIMIT 1").fetchone()
        return self._run(r) if r else None

    @staticmethod
    def _run(r: sqlite3.Row) -> dict[str, Any]:
        return {"id": r["id"], "started_at": r["started_at"], "finished_at": r["finished_at"],
                "status": r["status"],
                "stats": redact_obj(json.loads(r["stats_json"])) if r["stats_json"] else None,
                "error": redact(r["error"])}
