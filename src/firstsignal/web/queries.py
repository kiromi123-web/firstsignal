"""Read-only queries backing the JSON API."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from .. import source_config, topics
from ..cards import BJT
from ..config import Config, SourceConfig
from ..eventstore import EventStore
from ..snapshots import PageSnapshots
from ..sources import REGISTRY
from ..sources.policy_watch import DEFAULT_PAGES, changed_lines
from ..storage import Store

ENV_HINT = "在本页点「配置密钥」保存，下次扫描生效；也可以写进服务器的 .env（参考 .env.example）后重启服务"
MAX_DIFF_LINES = 400


def _source_rows(store: Store) -> dict[str, dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT source, COUNT(*) n, MAX(fetched_at) last FROM raw_items GROUP BY source").fetchall()
    return {r["source"]: {"item_count": r["n"], "last_fetch": r["last"]} for r in rows}


def sources_status(cfg: Config, es: EventStore, store: Store) -> list[dict[str, Any]]:
    last = es.last_run()
    skipped = ((last or {}).get("stats") or {}).get("skipped_sources", {})
    fetched = ((last or {}).get("stats") or {}).get("items", {})
    db = _source_rows(store)
    configured = {s.name: s for s in cfg.sources}
    # admin overrides and saved credentials (booleans only, never values); registered sources only
    state = {s["name"]: s for s in source_config.state(cfg, source_config.SourceOverrides(store).all())}
    names = list(configured) + sorted(n for n in REGISTRY if n not in configured)
    out = []
    for name in names:
        sc = configured.get(name)
        cls = REGISTRY.get(name)
        st = state.get(name)
        creds = st["credentials"] if st else []
        enabled = st["enabled"] if st else bool(sc and sc.enabled)
        missing = st["missing_credentials"] if st else []
        opt_missing = [c["name"] for c in creds if not c["required"] and not c["configured"]]
        opt_missing += [k for k in source_config.ENV_ONLY.get(name, []) if not os.environ.get(k)]
        out.append({
            "name": name,
            "layer": getattr(cls, "layer", "?") if cls else "?",
            "board": getattr(cls, "board", "tech") if cls else "tech",
            "description": ((cls.__doc__ or "").strip().splitlines() or [""])[0] if cls else "",
            "registered": cls is not None,
            "configured": sc is not None or enabled,  # listed in YAML, or switched on in the console
            "in_yaml": sc is not None,
            "yaml_enabled": sc.enabled if sc else None,
            "enabled": enabled,
            "enabled_override": st["enabled_override"] if st else None,
            "credentials": creds,
            "last_fetch": db.get(name, {}).get("last_fetch"),
            "item_count": db.get(name, {}).get("item_count", 0),
            "last_run_items": fetched.get(name),
            "skipped_reason": skipped.get(name),
            "missing_env": missing,
            "optional_missing_env": opt_missing,
            "env_hint": ENV_HINT if missing or opt_missing else None,
        })
    return out


def stats(cfg: Config, es: EventStore, store: Store, board: str = "tech") -> dict[str, Any]:
    conn = store.conn
    today = datetime.now(timezone.utc).astimezone(BJT).replace(hour=0, minute=0, second=0, microsecond=0)
    today_iso = today.astimezone(timezone.utc).isoformat()
    min_score = cfg.thresholds.min_score
    last = es.last_run()
    running = conn.execute("SELECT id FROM runs WHERE status='running' ORDER BY started_at DESC").fetchone()
    return {
        "items": conn.execute("SELECT COUNT(*) FROM raw_items").fetchone()[0],
        "events": conn.execute("SELECT COUNT(*) FROM events WHERE board=? AND merged_into IS NULL", (board,)).fetchone()[0],
        "events_today": conn.execute("SELECT COUNT(*) FROM events WHERE board=? AND merged_into IS NULL AND first_seen >= ?",
                                     (board, today_iso)).fetchone()[0],
        # events per whole-point score, so the feed's 「≥N 分」 count covers the board, not just the loaded page
        "score_hist": {int(r[0]): r[1] for r in conn.execute(
            "SELECT CAST(score AS INTEGER), COUNT(*) FROM events WHERE board=? AND merged_into IS NULL GROUP BY 1", (board,))},
        "events_above_min": conn.execute("SELECT COUNT(*) FROM events WHERE board=? AND merged_into IS NULL AND score >= ?",
                                         (board, min_score)).fetchone()[0],
        "cards": (conn.execute("SELECT COUNT(*) FROM cards WHERE lens=?", (board,)) if board != "tech" else
                  conn.execute("SELECT COUNT(*) FROM cards WHERE lens NOT IN ('stocks','crypto')")).fetchone()[0],
        "board": board,
        "boards": {r[0]: r[1] for r in conn.execute("SELECT board, COUNT(*) FROM events WHERE merged_into IS NULL GROUP BY board")},
        "min_score": min_score,
        "candidate_score": cfg.thresholds.candidate_score,
        "lens": cfg.lens,
        "sources": sources_status(cfg, es, store),
        "last_run": last,
        "last_run_at": (last or {}).get("finished_at"),
        "running_run_id": running["id"] if running else None,
    }


def cards(store: Store, limit: int = 100) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT event_id, lens, score, markdown, created_at, review_due, reviewed FROM cards "
        "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) | {"reviewed": bool(r["reviewed"]),
                       "title": (r["markdown"].splitlines()[2].lstrip("# ") if r["markdown"].count("\n") > 2 else "")}
            for r in rows]


def annotate_folds(store: Store, events: list[dict[str, Any]]) -> None:
    """Topic events get `fold` (vendor, when region-locked) and `last_seen` (newest item) so the feed can
    stack same-vendor topics active within 3 days of each other under one card."""
    try:
        em = {k: {"vendor": v, "region_locked": bool(r)} for k, v, r in
              store.conn.execute("SELECT key, vendor, region_locked FROM emergent_topics")}
    except Exception:  # table appears with the first emergent-topic refresh
        em = {}
    for e in events:
        key = e.get("canonical_key") or ""
        if not key.startswith("topic:"):
            continue
        e["fold"] = topics.fold_key(key[6:], em.get(key[6:]))
        e["last_seen"] = max((i.get("published_at") or "" for i in e.get("items") or []), default=None) or e.get("first_seen")


def effective_sources(cfg: Config, store: Store) -> list[SourceConfig]:
    """Sources as the next scan will see them: firstsignal.yaml plus the admin's overrides."""
    return source_config.effective_sources(cfg, source_config.SourceOverrides(store).all())


def _policy_pages(cfg: Config, store: Store) -> list[dict[str, str]]:
    sc = next((s for s in effective_sources(cfg, store) if s.name == "policy_watch"), None)
    return (sc.params.get("pages") if sc else None) or DEFAULT_PAGES


def policy(cfg: Config, store: Store) -> list[dict[str, Any]]:
    snaps = PageSnapshots(store)
    pages = _policy_pages(cfg, store)
    out = []
    for page in pages:
        url = page["url"]
        rows = snaps.conn.execute(
            "SELECT hash, text, ts FROM page_snapshots WHERE url=? ORDER BY ts DESC, rowid DESC LIMIT 2",
            (url,)).fetchall()
        total = snaps.conn.execute("SELECT COUNT(*) FROM page_snapshots WHERE url=?", (url,)).fetchone()[0]
        check = snaps.conn.execute("SELECT ts, status, error FROM page_checks WHERE url=?", (url,)).fetchone()
        diff: list[str] = []
        if len(rows) == 2:
            diff = changed_lines(rows[1][1], rows[0][1])
        status = "pending" if total == 0 else "baseline" if total == 1 else "changed"
        # What the reader made of each change: `read` = verdict on the newest one (None = not read yet),
        # `changes` = the recent ones where a rule really changed.
        reads = snaps.reads(url)
        read = next((r for r in reads if rows and r["ts"] == rows[0][2]), None)
        out.append({
            "name": page.get("name", url), "url": url, "status": status,
            "read": read,
            "changes": [r for r in reads if r.get("substantive")][:5],
            "snapshots": total,
            "last_snapshot": rows[0][2] if rows else None,
            "last_checked": check[0] if check else (rows[0][2] if rows else None),
            "last_check_status": check[1] if check else None,
            "error": check[2] if check else None,
            "text_chars": len(rows[0][1]) if rows else 0,
            "diff": diff[:MAX_DIFF_LINES],
            "diff_truncated": len(diff) > MAX_DIFF_LINES,
        })
    return out
