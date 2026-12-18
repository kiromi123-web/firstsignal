"""Hacker News via the official Algolia search API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, from_epoch, make_client
from .base import Source, register

API = "https://hn.algolia.com/api/v1/search_by_date"
DEFAULT_KEYWORDS = ["waitlist", "MRR", "self-hosted", "API pricing", "open source"]


@register
class HackerNewsSource(Source):
    name = "hackernews"
    layer = "primary"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.keywords: list[str] = cfg.get("keywords", DEFAULT_KEYWORDS)
        self.hits_per_page: int = int(cfg.get("hits_per_page", 100))
        self.client = make_client(client)

    def _query(self, params: dict[str, Any]) -> list[dict]:
        resp = self.client.get(API, params=params)
        resp.raise_for_status()
        return resp.json().get("hits", [])

    def fetch(self, since: datetime) -> list[RawItem]:
        ts = int(aware(since).timestamp())
        base = {"numericFilters": f"created_at_i>{ts}", "hitsPerPage": self.hits_per_page}
        hits = self._query({**base, "tags": "(story,show_hn)"})
        if self.keywords:
            query = " OR ".join(self.keywords)
            hits += self._query({**base, "tags": "story", "query": query, "advancedSyntax": "true"})
        seen: set[str] = set()
        items: list[RawItem] = []
        for h in hits:
            hn_id = str(h.get("objectID") or h.get("story_id") or "")
            if not hn_id or hn_id in seen:
                continue
            seen.add(hn_id)
            items.append(self._to_item(h, hn_id))
        return items

    def _to_item(self, h: dict, hn_id: str) -> RawItem:
        hn_url = f"https://news.ycombinator.com/item?id={hn_id}"
        linked = h.get("url") or None
        published = from_epoch(h["created_at_i"]) if h.get("created_at_i") else aware(
            datetime.fromisoformat(str(h.get("created_at", "")).replace("Z", "+00:00"))
        )
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=hn_id,
            url=hn_url,
            title=h.get("title") or h.get("story_title") or "",
            text=h.get("story_text") or "",
            author=h.get("author"),
            published_at=published,
            metrics={
                "points": int(h.get("points") or 0),
                "num_comments": int(h.get("num_comments") or 0),
                "linked_url": linked,
                "hn_id": hn_id,
            },
        )
