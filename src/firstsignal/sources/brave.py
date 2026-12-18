"""Brave Search API (official, paid per request; $5 free credit/month ≈ 1000 requests).

Used as a compliant, low-frequency window into sites we cannot read directly (e.g. Reddit, whose API is
closed to self-serve apps and whose robots.txt disallows crawling). Index lag is days, not minutes —
treat it as a supplement, not a realtime source. Each query has its own cadence to stay in the free tier.
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..storage import Store
from ._http import make_client, parse_iso
from .base import Source, SourceSkipped, register

API = "https://api.search.brave.com/res/v1/web/search"
NEWS_API = "https://api.search.brave.com/res/v1/news/search"
# Reddit is covered near-realtime by reddit_arctic; Brave stays on sites with no other window.
DEFAULT_QUERIES = [
    {"name": "Indie Hackers 收入", "q": "site:indiehackers.com MRR", "freshness": "pw", "every_hours": 12,
     "require": "indiehackers.com"},
    {"name": "Indie Hackers 首单", "q": "site:indiehackers.com first customers revenue", "freshness": "pw",
     "every_hours": 12, "require": "indiehackers.com"},
]
_REDDIT_PREFIX = re.compile(r"^r/\w+ on Reddit:\s*")
_AGE = re.compile(r"(\d+)\s+(minute|hour|day|week)s?\s+ago", re.I)


def _published(r: dict, now: datetime) -> datetime | None:
    if r.get("page_age"):
        try:
            return parse_iso(r["page_age"])
        except ValueError:
            pass
    m = _AGE.search(r.get("age") or "")
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        return now - timedelta(**{unit + "s": n})
    return None


@register
class BraveSearchSource(Source):
    """Brave 搜索：低频补充 Reddit / Indie Hackers 等无法直连站点的新帖（索引延迟数天）"""

    name = "brave_search"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None, api_key: str | None = None):
        cfg = config or {}
        self.api_key = api_key if api_key is not None else os.environ.get("BRAVE_API_KEY", "")
        self.queries: list[dict[str, Any]] = cfg.get("queries", DEFAULT_QUERIES)
        self.max_age_days: float = float(cfg.get("max_age_days", 8))
        self.store = store
        self.client = make_client(client)

    def _due(self, key: str, every_h: float, now: datetime) -> bool:
        if self.store is None:
            return True
        row = self.store.conn.execute("SELECT MAX(value) FROM metric_snapshots WHERE key=? AND metric='ts'",
                                      (key,)).fetchone()
        return not (row and row[0]) or (now.timestamp() - row[0]) >= every_h * 3600 - 300

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.api_key:
            raise SourceSkipped("brave_search: BRAVE_API_KEY not set")
        now, out = datetime.now(timezone.utc), []
        for q in self.queries:
            key = "brave:" + hashlib.sha1(q["q"].encode()).hexdigest()[:10]
            if not self._due(key, float(q.get("every_hours", 12)), now):
                continue
            params = {"q": q["q"], "count": int(q.get("count", 20))}
            if q.get("freshness"):
                params["freshness"] = q["freshness"]
            resp = self.client.get(API, params=params, headers={"X-Subscription-Token": self.api_key,
                                                                "Accept": "application/json"})
            resp.raise_for_status()
            for r in (resp.json().get("web") or {}).get("results") or []:
                url = r.get("url") or ""
                if q.get("require") and q["require"] not in url.lower():
                    continue  # Brave's site: + freshness mix returns off-topic pages; keep only the asked-for site
                ts = _published(r, now)
                if ts is None or (now - ts).days > self.max_age_days:
                    continue
                out.append(RawItem(
                    source=self.name, layer=self.layer, external_id=url, url=url,
                    title=_REDDIT_PREFIX.sub("", r.get("title") or "")[:240],
                    text=re.sub(r"<[^>]+>", "", r.get("description") or "")[:800],
                    published_at=min(ts, now),
                    metrics={"search": q.get("name") or q["q"], "site": url.split("/")[2] if "//" in url else ""},
                ))
            if self.store is not None:
                self.store.add_snapshot(key, "ts", now.timestamp(), now)
        return out


def search(client: httpx.Client, api_key: str, q: str, kind: str, since: datetime, lang: str = "en",
           count: int = 20, now: datetime | None = None) -> list[RawItem]:
    """One keyword search for a custom board: kind "web" or "news", limited to pages dated since `since`.

    freshness takes a date range ("2026-12-15to2026-12-18"); results without a date are dropped because the
    board ranks by freshness. Billed per request — callers cap how many they make."""
    now = now or datetime.now(timezone.utc)
    params: dict[str, Any] = {"q": q, "count": count, "freshness": f"{since:%Y-%m-%d}to{now:%Y-%m-%d}",
                              "search_lang": "zh-hans" if lang == "zh" else "en"}
    resp = client.get(NEWS_API if kind == "news" else API, params=params,
                      headers={"X-Subscription-Token": api_key, "Accept": "application/json"})
    resp.raise_for_status()
    data = resp.json()
    rows = data.get("results") if kind == "news" else (data.get("web") or {}).get("results")
    out = []
    for r in rows or []:
        url = r.get("url") or ""
        ts = _published(r, now)
        if not url or ts is None or ts < since - timedelta(hours=12):
            continue
        site = ((r.get("meta_url") or {}).get("hostname") or (url.split("/")[2] if "//" in url else "")).removeprefix("www.")
        out.append(RawItem(
            source="brave", layer="discussion" if kind == "web" else "fact", external_id=url, url=url,
            title=re.sub(r"<[^>]+>", "", _REDDIT_PREFIX.sub("", r.get("title") or ""))[:240],
            text=re.sub(r"<[^>]+>", "", r.get("description") or "")[:800],
            published_at=min(ts, now), metrics={"search": q, "kind": kind, "site": site}))
    return out
