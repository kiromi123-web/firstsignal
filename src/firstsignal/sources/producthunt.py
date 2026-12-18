"""Product Hunt: official GraphQL API v2 with token, public Atom feed without."""

from __future__ import annotations

import html
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, register

GRAPHQL = "https://api.producthunt.com/v2/api/graphql"
FEED = "https://www.producthunt.com/feed"
ATOM = "{http://www.w3.org/2005/Atom}"
QUERY = """query($order: PostsOrder, $after: DateTime, $first: Int) {
  posts(order: $order, postedAfter: $after, first: $first) { edges { node {
    id name tagline description slug url website votesCount commentsCount createdAt featuredAt
    user { username } topics(first: 5) { edges { node { name } } } } } } }"""
TAG_RE = re.compile(r"<[^>]+>")


@register
class ProductHuntSource(Source):
    """Product Hunt 新品（PRODUCTHUNT_TOKEN → GraphQL 含票数；否则公开 Atom feed）"""

    name = "producthunt"
    layer = "primary"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None):
        cfg = config or {}
        self.orders: list[str] = cfg.get("orders", ["NEWEST", "RANKING"])
        self.first: int = int(cfg.get("first", 50))
        self.token = token if token is not None else os.environ.get("PRODUCTHUNT_TOKEN")
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        return self._graphql(since) if self.token else self._feed(since)

    def _graphql(self, since: datetime) -> list[RawItem]:
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        after = aware(since).strftime("%Y-%m-%dT%H:%M:%SZ")
        seen: dict[str, RawItem] = {}
        for order in self.orders:
            body = {"query": QUERY, "variables": {"order": order, "after": after, "first": self.first}}
            resp = self.client.post(GRAPHQL, json=body, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            if data.get("errors"):
                raise RuntimeError(f"producthunt: {data['errors'][0].get('message', 'graphql error')}")
            for edge in (((data.get("data") or {}).get("posts") or {}).get("edges") or []):
                n = edge.get("node") or {}
                if n.get("id") and n["id"] not in seen:
                    seen[n["id"]] = self._node_item(n)
        return list(seen.values())

    def _node_item(self, n: dict) -> RawItem:
        topics = [e["node"]["name"] for e in ((n.get("topics") or {}).get("edges") or [])]
        return RawItem(
            source=self.name, layer=self.layer, external_id=str(n["id"]),
            url=n.get("url") or f"https://www.producthunt.com/posts/{n.get('slug', '')}",
            title=f"{n.get('name', '')} — {n.get('tagline', '')}".strip(" —"),
            text=n.get("description") or "",
            author=(n.get("user") or {}).get("username"),
            published_at=parse_iso(n.get("featuredAt") or n["createdAt"]),
            metrics={"votes": int(n.get("votesCount") or 0), "comments": int(n.get("commentsCount") or 0),
                     "linked_url": n.get("website"), "topics": topics},
        )

    def _feed(self, since: datetime) -> list[RawItem]:
        resp = self.client.get(FEED)
        resp.raise_for_status()
        cutoff = aware(since)
        items: list[RawItem] = []
        for e in ET.fromstring(resp.content).iter(f"{ATOM}entry"):
            get = lambda tag: (e.findtext(f"{ATOM}{tag}") or "").strip()  # noqa: E731
            stamps = [parse_iso(s) for s in (get("published"), get("updated")) if s]
            link = e.find(f"{ATOM}link")
            url = link.get("href", "") if link is not None else ""
            if not stamps or not url or max(stamps) < cutoff:
                continue
            # entries are listed when featured; `published` can predate that, so use the later stamp
            text = html.unescape(TAG_RE.sub(" ", html.unescape(get("content"))))
            tagline = re.sub(r"\s+", " ", text.split("Discussion")[0]).strip()
            items.append(RawItem(
                source=self.name, layer=self.layer, external_id=get("id").rsplit("/", 1)[-1] or url,
                url=url, title=f"{get('title')} — {tagline}".strip(" —"), text=tagline,
                author=(e.findtext(f"{ATOM}author/{ATOM}name") or "").strip() or None,
                published_at=max(stamps), metrics={"via": "feed"},
            ))
        return items
