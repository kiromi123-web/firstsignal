"""Daily candidate digest: events scoring in [candidate_score, min_score) — "worth a look", not a full card.

Sent at most once per Beijing-time day, after FS_DIGEST_HOUR (default 8). Each event appears in at
most one digest. State lives in metric_snapshots, so no schema change is needed.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import Card, Event, ScoreBreakdown

BJT = timezone(timedelta(hours=8))
CLAIM = {"已核实": "✅已核实", "自述未核实": "⚠️自述未核实"}


def _sent_today(store, today: int) -> bool:
    row = store.conn.execute(
        "SELECT MAX(value) FROM metric_snapshots WHERE key='digest:last' AND metric='date'").fetchone()
    return bool(row and row[0] and int(row[0]) >= today)


def _already_listed(store, event_id: str) -> bool:
    return store.conn.execute("SELECT 1 FROM metric_snapshots WHERE key=? AND metric='digest' LIMIT 1",
                              (f"digest:ev:{event_id}",)).fetchone() is not None


def candidates(scored: list[tuple[Event, ScoreBreakdown]], lo: float, hi: float, store, limit: int = 10):
    return [(e, b) for e, b in scored if lo <= b.total < hi and not _already_listed(store, e.id)][:limit]


def render(items: list[tuple[Event, ScoreBreakdown]], extras: dict[str, dict[str, Any]], day: str) -> str:
    base = os.environ.get("FS_PUBLIC_URL", "").rstrip("/")
    lines = [f"📋 FirstSignal 每日候选 · {day}（{len(items)} 条，50–60 分：值得看一眼，未到推送线）", ""]
    for i, (ev, bd) in enumerate(items, 1):
        x = extras.get(ev.id) or {}
        title = x.get("headline_zh") or ev.title[:80]
        board = {"stocks": "股票", "crypto": "加密货币"}.get(getattr(ev, "board", "tech"), "")
        tags = [board, bd.barrier_type, CLAIM.get(x.get("claim_status") or "", "")]
        zh = x.get("zh_check")
        if zh:
            tags.append(f"中文圈 {zh.get('total', '?')} 帖")
        link = f"{base}/#/event/{ev.id}" if base else (ev.items[0].url if ev.items else "")
        lines.append(f"{i}. **{bd.total:.0f}分** {title}")
        lines.append(f"   {' · '.join(t for t in tags if t)}" + (f" · {link}" if link else ""))
        if x.get("one_liner_zh"):
            lines.append(f"   {x['one_liner_zh']}")
    return "\n".join(lines) + "\n"


def maybe_send(scored, extras, store, sinks, lo: float, hi: float, now: datetime, dry_run: bool) -> int:
    """Send today's digest if due. Returns the number of events included (0 if not sent)."""
    bj = now.astimezone(BJT)
    today = int(bj.strftime("%Y%m%d"))
    if dry_run or bj.hour < int(os.environ.get("FS_DIGEST_HOUR", "8")) or _sent_today(store, today):
        return 0
    items = candidates(scored, lo, hi, store)
    if not items:
        return 0
    md = render(items, extras, bj.strftime("%Y-%m-%d"))
    card = Card(event_id=f"digest-{today}", lens="digest", score=0.0, breakdown=ScoreBreakdown(),
                markdown=md, created_at=now, review_due=now)
    for sink in sinks:
        try:
            sink.send(card, f"FirstSignal 每日候选 {bj:%m-%d}")
        except Exception:  # one bad sink must not block the others
            pass
    store.add_snapshot("digest:last", "date", today, now)
    for ev, _ in items:
        store.add_snapshot(f"digest:ev:{ev.id}", "digest", today, now)
    return len(items)
