"""Reddit via Arctic Shift (arctic-shift.photon-reddit.com), a public Reddit archive for researchers.

Near-realtime (minutes of lag), JSON, no key. We call its public API — we do not touch reddit.com.
Caveats: third-party service (could disappear, like Pushshift did); scores/comment counts are captured
at ingestion so they are ~1 — use the text, not velocity. Research / self-use only: before any
commercial use, drop this source or obtain Reddit's data license.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..storage import Store
from ._http import aware, from_epoch, make_client
from .base import Source, register

API = "https://arctic-shift.photon-reddit.com/api/posts/search"
DEFAULT_SUBS = ["SaaS", "SideProject", "indiehackers", "microsaas", "Entrepreneur", "EntrepreneurRideAlong",
                "startups", "AI_Agents", "LocalLLaMA", "ClaudeAI", "ChatGPT", "OpenAI", "selfhosted", "nocode"]


@register
class RedditArcticSource(Source):
    """Reddit 新帖（经 Arctic Shift 研究存档，延迟约几分钟；仅自用）"""

    name = "reddit_arctic"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None):
        cfg = config or {}
        self.subreddits: list[str] = cfg.get("subreddits", DEFAULT_SUBS)
        self.limit: int = min(100, int(cfg.get("limit", 100)))
        self.min_chars: int = int(cfg.get("min_chars", 40))  # drop link-only / empty posts
        self.pause: float = float(cfg.get("pause_seconds", 2.0))  # be gentle with a volunteer-run service
        self.store = store
        self.client = make_client(client, timeout=30.0)

    def _last(self) -> datetime | None:
        if self.store is None:
            return None
        row = self.store.conn.execute(
            "SELECT MAX(value) FROM metric_snapshots WHERE key='reddit_arctic:last' AND metric='ts'").fetchone()
        return from_epoch(row[0]) if row and row[0] else None

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        start = aware(since)
        last = self._last()
        if last is not None and last > start:
            start = last - timedelta(minutes=30)  # overlap: archive ingestion lags a little
        out: list[RawItem] = []
        errors: list[str] = []
        for i, sub in enumerate(self.subreddits):
            if i:
                time.sleep(self.pause)
            rows = None
            for attempt in range(3):  # 422 "Timeout. Maybe slow down a bit" = server busy → back off, retry
                try:
                    resp = self.client.get(API, params={"subreddit": sub, "limit": self.limit, "sort": "desc",
                                                        "after": start.strftime("%Y-%m-%dT%H:%M:%S")})
                    if resp.status_code in (422, 429, 503) and attempt < 2:
                        time.sleep(self.pause * 3 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    rows = resp.json().get("data") or []
                    break
                except (httpx.HTTPError, ValueError) as e:
                    if attempt == 2:
                        errors.append(f"{sub}: {type(e).__name__}")
            if rows is None:
                if not any(e.startswith(f"{sub}:") for e in errors):
                    errors.append(f"{sub}: busy")
                continue
            for p in rows:
                if p.get("removed_by_category") or p.get("over_18") or p.get("stickied"):
                    continue
                title, body = (p.get("title") or "").strip(), (p.get("selftext") or "").strip()
                if body in ("[removed]", "[deleted]"):
                    body = ""
                if len(title) + len(body) < self.min_chars:
                    continue
                link = p.get("url") or ""
                out.append(RawItem(
                    source=self.name, layer=self.layer, external_id=str(p["id"]),
                    url="https://www.reddit.com" + (p.get("permalink") or f"/comments/{p['id']}"),
                    title=title[:300], text=body[:1500], author=p.get("author"),
                    published_at=from_epoch(p["created_utc"]),
                    metrics={"subreddit": p.get("subreddit") or sub, "score": p.get("score"),
                             "num_comments": p.get("num_comments"), "flair": p.get("link_flair_text"),
                             **({"linked_url": link} if link and "reddit.com" not in link and "redd.it" not in link else {})},
                ))
        if errors and len(errors) == len(self.subreddits):
            raise RuntimeError("arctic shift unreachable: " + "; ".join(errors)[:180])
        if self.store is not None:
            self.store.add_snapshot("reddit_arctic:last", "ts", now.timestamp(), now)
        return out
