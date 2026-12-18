"""Reddit via the official OAuth API (client_credentials)."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, from_epoch, make_client
from .base import Source, SourceSkipped, register

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API = "https://oauth.reddit.com"
DEFAULT_SUBS = ["SaaS", "SideProject", "indiehackers", "LocalLLaMA", "selfhosted"]


@register
class RedditSource(Source):
    name = "reddit"
    layer = "primary"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.subreddits: list[str] = cfg.get("subreddits", DEFAULT_SUBS)
        self.limit: int = int(cfg.get("limit", 100))
        self.client_id = cfg.get("client_id") or os.environ.get("REDDIT_CLIENT_ID")
        self.secret = cfg.get("client_secret") or os.environ.get("REDDIT_CLIENT_SECRET")
        self.user_agent = cfg.get("user_agent") or os.environ.get("REDDIT_USER_AGENT")
        self._client = client

    def _token(self, client: httpx.Client) -> str:
        resp = client.post(
            TOKEN_URL,
            auth=(self.client_id, self.secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": self.user_agent},
        )
        resp.raise_for_status()
        token = resp.json().get("access_token")
        if not token:
            raise SourceSkipped("reddit: no access_token in response")
        return token

    def fetch(self, since: datetime) -> list[RawItem]:
        if not (self.client_id and self.secret and self.user_agent):
            raise SourceSkipped("reddit: REDDIT_CLIENT_ID/SECRET/USER_AGENT not set")
        client = make_client(self._client)
        token = self._token(client)
        headers = {"Authorization": f"bearer {token}", "User-Agent": self.user_agent}
        cutoff = aware(since)
        items: list[RawItem] = []
        for sub in self.subreddits:
            resp = client.get(f"{API}/r/{sub}/new", params={"limit": self.limit}, headers=headers)
            resp.raise_for_status()
            for child in resp.json().get("data", {}).get("children", []):
                d = child.get("data", {})
                if not d.get("created_utc"):
                    continue
                published = from_epoch(d["created_utc"])
                if published < cutoff:
                    continue
                items.append(self._to_item(d, published))
        return items

    def _to_item(self, d: dict, published: datetime) -> RawItem:
        permalink = f"https://www.reddit.com{d.get('permalink', '')}"
        linked = d.get("url") if not d.get("is_self") else None
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=str(d.get("name") or d.get("id")),
            url=permalink,
            title=d.get("title", ""),
            text=d.get("selftext") or "",
            author=d.get("author"),
            published_at=published,
            metrics={
                "score": int(d.get("score") or 0),
                "num_comments": int(d.get("num_comments") or 0),
                "subreddit": d.get("subreddit"),
                "linked_url": linked,
            },
        )
