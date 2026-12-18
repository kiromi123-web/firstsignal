"""GitHub: new repos gaining stars, star-surge detection on recent repos, Chinese-README check (REST v3)."""

from __future__ import annotations

import base64
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import CJK_RE, aware, has_cjk, make_client, parse_iso
from .base import Source, register

API = "https://api.github.com"


def star_key(item: RawItem) -> str:
    """Snapshot key for a GitHub item; matches normalize.canonical_key (gh:owner/repo)."""
    return f"gh:{item.external_id.split('#', 1)[0].lower()}"


def snapshot_stars(store, items: list[RawItem], ts: datetime | None = None) -> None:
    """Record a star snapshot for each GitHub item (call after fetch)."""
    for it in items:
        if it.source == "github" and "stars" in it.metrics and not it.metrics.get("surge"):
            store.add_snapshot(star_key(it), "stars", it.metrics["stars"], ts)


def stars_per_day(it: RawItem, store, now: datetime) -> float:
    """Star velocity from 48h of snapshots; falls back to lifetime average (stars / repo age)."""
    if it.metrics.get("stars_per_day_24h") is not None:
        return float(it.metrics["stars_per_day_24h"])
    if store is not None:
        v = store.velocity(star_key(it), "stars", hours=48, now=now)
        if v is not None:
            return max(0.0, v)
    age_days = max(1 / 24, (now - aware(it.published_at)).total_seconds() / 86400)
    return it.metrics["stars"] / age_days


def zh_ratio(text: str) -> float:
    """Share of CJK characters among letters/CJK in a README."""
    cjk = len(CJK_RE.findall(text))
    latin = sum(ch.isascii() and ch.isalpha() for ch in text)
    return cjk / max(1, cjk + latin / 5)  # ~5 latin letters ≈ 1 word ≈ 1 CJK char


@register
class GitHubSource(Source):
    """New repos + surge detection. Caller stores star snapshots after fetch (pipeline does)."""

    name = "github"
    layer = "fact"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None, store=None):
        cfg = config or {}
        self.min_stars: int = int(cfg.get("min_stars", 20))
        self.topics: list[str] = cfg.get("topics", [])
        self.keywords: list[str] = cfg.get("keywords", [])
        self.per_page: int = int(cfg.get("per_page", 50))
        self.watch_days: int = int(cfg.get("watch_days", 14))
        self.watch_limit: int = int(cfg.get("watch_limit", 150))
        self.watch_min_stars: int = int(cfg.get("watch_min_stars", 50))
        self.surge_min: float = float(cfg.get("surge_min_per_day", 50))
        self.readme_limit: int = int(cfg.get("readme_limit", 60))
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        self.client = make_client(client)
        self.store = store

    def queries(self, since: datetime) -> list[str]:
        base = f"created:>{aware(since).strftime('%Y-%m-%d')} stars:>{self.min_stars}"
        return [base] + [f"{base} topic:{t}" for t in self.topics] + [f'"{k}" {base}' for k in self.keywords]

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def fetch(self, since: datetime) -> list[RawItem]:
        items: dict[str, RawItem] = {}
        for q in self.queries(since):
            resp = self.client.get(f"{API}/search/repositories", headers=self._headers(),
                                   params={"q": q, "sort": "stars", "order": "desc", "per_page": self.per_page})
            resp.raise_for_status()
            for repo in resp.json().get("items", []):
                it = self._to_item(repo)
                items.setdefault(it.external_id, it)
        if self.store is not None and self.token:  # extra calls only when we have the 5000/h quota
            self._readmes(list(items.values()))
            items.update({it.external_id: it for it in self._surges(set(items))})
        return list(items.values())

    # --- Chinese README (cached per repo as a snapshot metric) ---
    def _readmes(self, items: list[RawItem]) -> None:
        done = 0
        for it in sorted(items, key=lambda i: -i.metrics.get("stars", 0)):
            key = star_key(it)
            row = self.store.conn.execute(
                "SELECT value FROM metric_snapshots WHERE key=? AND metric='zh_readme' LIMIT 1", (key,)).fetchone()
            if row is None:
                if done >= self.readme_limit:
                    continue
                done += 1
                ratio = self._readme_zh(it.external_id)
                if ratio is None:
                    continue
                self.store.add_snapshot(key, "zh_readme", ratio)
            else:
                ratio = row[0]
            it.metrics["zh_readme_ratio"] = round(float(ratio), 2)
            it.metrics["has_zh_readme"] = it.metrics.get("has_zh_readme") or float(ratio) >= 0.2

    def _readme_zh(self, full_name: str) -> float | None:
        try:
            r = self.client.get(f"{API}/repos/{full_name}/readme", headers=self._headers())
            if r.status_code == 404:
                return 0.0
            r.raise_for_status()
            text = base64.b64decode(r.json().get("content", "")).decode("utf-8", "ignore")[:20000]
            return zh_ratio(text)
        except (httpx.HTTPError, ValueError):
            return None

    # --- star surge on recently created repos already in the store ---
    def _surges(self, fresh: set[str]) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=self.watch_days)).isoformat()
        rows = self.store.conn.execute(
            "SELECT external_id FROM raw_items WHERE source='github' AND published_at>=? "
            "AND external_id NOT LIKE '%#%' ORDER BY published_at DESC", (cutoff,)).fetchall()
        out: list[RawItem] = []
        checked = 0
        for (name,) in rows:
            if name in fresh or checked >= self.watch_limit:
                continue
            checked += 1
            try:
                r = self.client.get(f"{API}/repos/{name}", headers=self._headers())
                r.raise_for_status()
            except httpx.HTTPError:
                continue
            it = self._to_item(r.json())
            if it.metrics["stars"] < self.watch_min_stars:
                continue
            self.store.add_snapshot(star_key(it), "stars", it.metrics["stars"], now)
            v24 = self.store.velocity(star_key(it), "stars", hours=24, now=now)
            age = max(1.0, (now - aware(it.published_at)).total_seconds() / 86400)
            avg = it.metrics["stars"] / age
            if v24 is not None and v24 >= self.surge_min and v24 >= 2 * avg:
                out.append(self._surge_item(it, v24, avg, now))
        return out

    def _surge_item(self, it: RawItem, v24: float, avg: float, now: datetime) -> RawItem:
        m = dict(it.metrics, surge=True, stars_per_day_24h=round(v24, 1), stars_per_day_avg=round(avg, 1))
        return it.model_copy(update={
            "external_id": f"{it.external_id}#surge-{now:%Y%m%d}",
            "title": f"⚡ 涨星加速 {it.external_id}：近 24h +{v24:.0f}/天（历史均值 {avg:.0f}/天）",
            "text": f"{it.text}\n建仓于 {aware(it.published_at):%Y-%m-%d}，当前 {it.metrics['stars']} star。",
            "published_at": now, "metrics": m})

    def _to_item(self, r: dict) -> RawItem:
        desc = r.get("description") or ""
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=r.get("full_name") or str(r.get("id")),
            url=r.get("html_url") or f"https://github.com/{r.get('full_name')}",
            title=f"{r.get('full_name')}: {desc}".strip().rstrip(":"),
            text=desc,
            author=(r.get("owner") or {}).get("login"),
            published_at=parse_iso(r["created_at"]),
            metrics={
                "stars": int(r.get("stargazers_count") or 0),
                "forks": int(r.get("forks_count") or 0),
                "language": r.get("language"),
                "has_zh_readme": has_cjk(desc),
                "topics": r.get("topics") or [],
            },
        )
