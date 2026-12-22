"""Feed ordering with time decay.

The stored `score` says how good a lead is in itself; it never decays, and briefs, reviews, 本周精选,
thresholds and pushes keep using it. The feed sorts by a separate *display score*:

    display = score × 0.5 ^ (hours since last activity / half-life of the board)

"Last activity" = the newest item's published_at (falls back to first_seen), the same clock the topic
cards' `last_seen` uses — so a topic that keeps getting new posts does not sink.

Half-lives are guesses to be tuned after launch; override per board with FS_HALF_LIFE_<BOARD> (hours),
e.g. FS_HALF_LIFE_TECH=144, and FS_HALF_LIFE_CUSTOM for 自建板块 (u:<id>).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

DEFAULT_HALF_LIFE_H = {"stocks": 24.0, "cn": 24.0, "crypto": 48.0, "tech": 144.0}
CUSTOM_HALF_LIFE_H = 72.0
SORTS = ("hot", "score", "new")


def half_life_hours(board: str | None) -> float:
    board = board or "tech"
    if board.startswith("u:"):
        key, default = "FS_HALF_LIFE_CUSTOM", CUSTOM_HALF_LIFE_H
    else:
        key, default = f"FS_HALF_LIFE_{board.upper()}", DEFAULT_HALF_LIFE_H.get(board, DEFAULT_HALF_LIFE_H["tech"])
    try:
        v = float(os.environ.get(key) or default)
    except ValueError:
        return default
    return v if v > 0 else default


def _parse(ts: Any) -> datetime | None:
    if not ts:
        return None
    if isinstance(ts, datetime):
        dt = ts
    else:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def last_activity(ev: dict[str, Any]) -> datetime | None:
    """Newest item published_at, else first_seen. Parsed, not string-compared ('Z' and '+00:00' both occur)."""
    stamps = [d for d in (_parse(i.get("published_at")) for i in ev.get("items") or []) if d]
    return max(stamps) if stamps else _parse(ev.get("first_seen"))


def decay(age_hours: float, half_life: float) -> float:
    return 0.5 ** (max(age_hours, 0.0) / half_life)  # items stamped in the future don't boost


def display_score(ev: dict[str, Any], now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    last = last_activity(ev)
    if last is None:
        return float(ev.get("score") or 0)
    age_h = (now - last).total_seconds() / 3600
    return float(ev.get("score") or 0) * decay(age_h, half_life_hours(ev.get("board")))


def annotate(ev: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Adds `last_active` (ISO), `display_score` (the 按热度 sort key, shown on the card as 热度 next to the stored
    score) and `half_life_h` (so the card can say how the heat was worked out)."""
    last = last_activity(ev)
    ev["last_active"] = last.astimezone(timezone.utc).isoformat() if last else None
    ev["display_score"] = round(display_score(ev, now), 3)
    ev["half_life_h"] = half_life_hours(ev.get("board"))
    return ev
