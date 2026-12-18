"""Hugging Face Hub: trending models and Spaces via the public Hub API."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, register

API = "https://huggingface.co/api"
SORTS = ["trendingScore", "likes7d", "downloads"]


@register
class HuggingFaceSource(Source):
    """Hugging Face 热门模型 / Spaces（公开 API，HF_TOKEN 可选）"""

    name = "huggingface"
    layer = "fact"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None, store=None):
        cfg = config or {}
        self.kinds: list[str] = cfg.get("kinds", ["models", "spaces"])
        self.limit: int = int(cfg.get("limit", 50))
        self.max_age_days: float = float(cfg.get("max_age_days", 30))
        self.token = token if token is not None else os.environ.get("HF_TOKEN")
        self.client = make_client(client)
        self.store = store

    def _list(self, kind: str) -> list[dict]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        last: Exception | None = None
        for sort in SORTS:
            resp = self.client.get(f"{API}/{kind}", params={"sort": sort, "limit": self.limit},
                                   headers=headers)
            if resp.status_code == 400:  # unknown sort key → try the next one
                last = httpx.HTTPStatusError("bad sort", request=resp.request, response=resp)
                continue
            resp.raise_for_status()
            return resp.json()
        raise last or RuntimeError("huggingface: no sort worked")

    def fetch(self, since: datetime) -> list[RawItem]:
        # Trending lists are rankings, not timelines: keep anything created recently enough.
        cutoff = min(aware(since), datetime.now(timezone.utc) - timedelta(days=self.max_age_days))
        items: list[RawItem] = []
        for kind in self.kinds:
            for rank, m in enumerate(self._list(kind), 1):
                it = self._to_item(kind, m, rank)
                if it is not None and it.published_at >= cutoff:
                    items.append(it)
        if self.store is not None:
            for it in items:
                key = f"hf:{it.external_id}"
                self.store.add_snapshot(key, "likes", it.metrics["likes"])
                self.store.add_snapshot(key, "trendingScore", it.metrics["trendingScore"])
        return items

    def _to_item(self, kind: str, m: dict, rank: int) -> RawItem | None:
        rid = m.get("id") or m.get("modelId")
        if not rid or not m.get("createdAt"):
            return None
        is_space = kind == "spaces"
        tags = [t for t in m.get("tags", []) if not t.startswith(("region:", "license:"))]
        task = m.get("pipeline_tag") or m.get("sdk") or ""
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=f"{'space' if is_space else 'model'}:{rid}",
            url=f"https://huggingface.co/{'spaces/' if is_space else ''}{rid}",
            title=f"{rid}" + (f" ({task})" if task else ""),
            text=" ".join(tags[:15]),
            author=rid.split("/")[0],
            published_at=parse_iso(m["createdAt"]),
            metrics={
                "likes": int(m.get("likes") or 0),
                "downloads": int(m.get("downloads") or 0),
                "trendingScore": float(m.get("trendingScore") or 0),
                "rank": rank,
                "kind": "space" if is_space else "model",
            },
        )
