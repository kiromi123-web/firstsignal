"""V2EX: public hot/latest topics; V2EX_TOKEN adds API v2 node feeds."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, from_epoch, make_client
from .base import Source, register

API = "https://www.v2ex.com/api"
DEFAULT_NODES = ["openai", "claude", "create", "programmer"]
MAX_TEXT = 300


@register
class V2EXSource(Source):
    """V2EX 热门/最新主题（公开 API；V2EX_TOKEN 可选，启用节点订阅）"""

    name = "v2ex"
    layer = "zh"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None):
        cfg = config or {}
        self.lists: list[str] = cfg.get("lists", ["hot", "latest"])
        self.nodes: list[str] = cfg.get("nodes", DEFAULT_NODES)
        self.token = token if token is not None else os.environ.get("V2EX_TOKEN")
        self.client = make_client(client)

    def _v1(self, which: str) -> list[dict]:
        resp = self.client.get(f"{API}/topics/{which}.json")
        resp.raise_for_status()
        return resp.json()

    def _v2_node(self, node: str) -> list[dict]:
        resp = self.client.get(f"{API}/v2/nodes/{node}/topics",
                               headers={"Authorization": f"Bearer {self.token}"})
        resp.raise_for_status()
        body = resp.json()
        topics = body.get("result") or []
        for t in topics:
            t.setdefault("node", {"name": node})
        return topics

    def fetch(self, since: datetime) -> list[RawItem]:
        topics: list[dict] = []
        for which in self.lists:
            topics += self._v1(which)
        if self.token:
            for node in self.nodes:
                try:
                    topics += self._v2_node(node)
                except httpx.HTTPError:
                    continue  # one bad node (or expired token) must not lose the public lists
        cutoff = aware(since)
        seen: set[str] = set()
        items: list[RawItem] = []
        for t in topics:
            tid = str(t.get("id") or "")
            if not tid or tid in seen or not t.get("created"):
                continue
            seen.add(tid)
            it = self._to_item(t, tid)
            if it.published_at >= cutoff:
                items.append(it)
        return items

    def _to_item(self, t: dict, tid: str) -> RawItem:
        content = " ".join((t.get("content") or "").split())
        node = (t.get("node") or {}).get("name")
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=tid,
            url=t.get("url") or f"https://www.v2ex.com/t/{tid}",
            title=t.get("title") or "",
            text=content[:MAX_TEXT],
            author=(t.get("member") or {}).get("username"),
            published_at=from_epoch(t["created"]),
            metrics={"replies": int(t.get("replies") or 0), "node": node},
        )
