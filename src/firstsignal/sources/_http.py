"""Shared HTTP helpers for sources."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

import httpx

from ..redact import LogFilter

# httpx logs the full URL of every request at INFO; keep query-string credentials out of the server log.
logging.getLogger("httpx").addFilter(LogFilter())

DEFAULT_TIMEOUT = 15.0
USER_AGENT = "FirstSignal/0.1 (+https://github.com/firstsignal)"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def make_client(client: httpx.Client | None = None, timeout: float = DEFAULT_TIMEOUT) -> httpx.Client:
    """Return the injected client or a fresh one with a timeout."""
    if client is not None:
        return client
    return httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True)


def has_cjk(text: str | None) -> bool:
    return bool(text) and bool(CJK_RE.search(text))


def from_epoch(ts: float | int) -> datetime:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc)


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── Anti-bot courtesy: sites like 知乎 / linux.do flag an IP after a burst. When they push back we stop
# asking for a few hours instead of retrying (no captcha solving, no fingerprint spoofing).

def cooldown_left(store, key: str, now: datetime | None = None) -> float:
    """Seconds left on a cooldown stored in metric_snapshots (0 if none / no store)."""
    if store is None:
        return 0.0
    row = store.conn.execute("SELECT MAX(value) FROM metric_snapshots WHERE key=? AND metric='cooldown_until'",
                             (key,)).fetchone()
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    return max(0.0, float(row[0]) - now_ts) if row and row[0] else 0.0


def set_cooldown(store, key: str, hours: float, now: datetime | None = None) -> None:
    if store is not None:
        now = now or datetime.now(timezone.utc)
        store.add_snapshot(key, "cooldown_until", now.timestamp() + hours * 3600, now)


def last_ts(store, key: str) -> float | None:
    if store is None:
        return None
    row = store.conn.execute("SELECT MAX(value) FROM metric_snapshots WHERE key=? AND metric='ts'", (key,)).fetchone()
    return float(row[0]) if row and row[0] else None


def is_due(store, key: str, every_hours: float, now: datetime | None = None) -> bool:
    last = last_ts(store, key)
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    return last is None or now_ts - last >= every_hours * 3600 - 300
