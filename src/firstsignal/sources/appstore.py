"""Apple App Store top charts (marketing RSS JSON), filtered to AI-looking apps."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import make_client, parse_iso
from .base import Source, register

API = "https://rss.marketingtools.apple.com/api/v2/{country}/apps/{chart}/{limit}/apps.json"
LEGACY = {"top-free": "topfreeapplications", "top-paid": "toppaidapplications",
          "top-grossing": "topgrossingapplications"}
DEFAULT_KEYWORDS = [
    "ai", "gpt", "chatgpt", "chat", "chatbot", "assistant", "llm", "agent", "copilot", "claude",
    "gemini", "grok", "perplexity", "deepseek", "photo generator", "video generator",
    "image generator", "ai video", "ai photo", "avatar", "voice clone", "transcribe",
]


def _kw_re(keywords: list[str]) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(k.lower()) for k in keywords) + r")(?![a-z0-9])")


@register
class AppStoreSource(Source):
    """App Store 美区免费/付费榜中的 AI 应用（Apple marketing RSS，无需 key）"""

    name = "appstore"
    layer = "fact"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store=None):
        cfg = config or {}
        self.country: str = cfg.get("country", "us")
        self.charts: list[str] = cfg.get("charts", ["top-free", "top-paid", "top-grossing"])
        self.limit: int = int(cfg.get("limit", 100))
        self.pattern = _kw_re(cfg.get("keywords", DEFAULT_KEYWORDS))
        self.client = make_client(client)
        self.store = store

    def _prev_rank(self, key: str) -> int | None:
        if self.store is None:
            return None
        row = self.store.conn.execute(
            "SELECT value FROM metric_snapshots WHERE key=? AND metric='rank' ORDER BY ts DESC LIMIT 1",
            (key,)).fetchone()
        return int(row[0]) if row else None

    def fetch(self, since: datetime) -> list[RawItem]:
        # Charts are snapshots, not timelines: every matching app is returned; `since` is unused.
        items: list[RawItem] = []
        now = datetime.now(timezone.utc)
        for chart in self.charts:
            results = self._chart(chart)
            for rank, app in enumerate(results, 1):
                genres = " ".join(g.get("name", "") for g in app.get("genres") or [])
                if not app.get("id") or not self.pattern.search(f"{app.get('name', '')} {genres}".lower()):
                    continue
                items.append(self._to_item(app, chart, rank, now))
        if self.store is not None:
            for it in items:
                self.store.add_snapshot(it.metrics["rank_key"], "rank", it.metrics["rank"], now)
        return items

    def _chart(self, chart: str) -> list[dict]:
        """New marketing-tools JSON first; fall back to the legacy iTunes RSS JSON (normalized)."""
        try:
            resp = self.client.get(API.format(country=self.country, chart=chart, limit=self.limit), timeout=8.0)
            resp.raise_for_status()
            return (resp.json().get("feed") or {}).get("results") or []
        except (httpx.HTTPError, ValueError):
            legacy = LEGACY.get(chart)
            if not legacy:
                raise
        resp = self.client.get(f"https://itunes.apple.com/{self.country}/rss/{legacy}/limit={self.limit}/json")
        resp.raise_for_status()
        entries = (resp.json().get("feed") or {}).get("entry") or []
        out = []
        for e in entries:
            cat = (e.get("category") or {}).get("attributes") or {}
            out.append({
                "id": ((e.get("id") or {}).get("attributes") or {}).get("im:id"),
                "name": (e.get("im:name") or {}).get("label", ""),
                "artistName": (e.get("im:artist") or {}).get("label"),
                "url": (e.get("id") or {}).get("label"),
                "releaseDate": ((e.get("im:releaseDate") or {}).get("label")),
                "genres": [{"name": cat.get("label", "")}],
                "summary": (e.get("summary") or {}).get("label", "")[:300],
            })
        return out

    def _to_item(self, app: dict, chart: str, rank: int, now: datetime) -> RawItem:
        key = f"appstore:{self.country}:{chart}:{app['id']}"
        prev = self._prev_rank(key)
        try:
            released = parse_iso(app["releaseDate"])
        except (KeyError, ValueError, AttributeError, TypeError):
            released = now
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=f"{self.country}:{chart}:{app['id']}",
            url=app.get("url") or f"https://apps.apple.com/{self.country}/app/id{app['id']}",
            title=f"{app.get('name', '')}（{self.country.upper()} {chart} #{rank}）",
            text=(" ".join(g.get("name", "") for g in app.get("genres") or []) + " " + app.get("summary", "")).strip(),
            author=app.get("artistName"),
            published_at=released,
            metrics={
                "rank": rank,
                "prev_rank": prev,
                "rank_change": (prev - rank) if prev is not None else None,
                "chart": chart,
                "rank_key": key,
            },
        )
