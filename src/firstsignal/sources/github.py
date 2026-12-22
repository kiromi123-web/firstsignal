"""GitHub: new repos gaining stars, star-surge detection on recent repos, Chinese-README check (REST v3),
and repos past their first weeks that take off (hot repos: the star pool here, the trending page in
github_trending.py)."""

from __future__ import annotations

import base64
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import CJK_RE, aware, from_epoch, has_cjk, make_client, parse_iso
from .base import Source, register

log = logging.getLogger("firstsignal.sources.github")

API = "https://api.github.com"

# ── hot repos: a repo older than the surge watch that gains stars fast ──
# stablyai/orca (created 2026-03-17) went from 177k to 199k stars in five days of December and was never
# fetched: the search below only asks for repos created inside the scan window, the surge watch only re-checks
# repos it already holds from their first two weeks. Two signals find such a repo, each feeding hot_item():
# the trending page (github_trending.py: "N stars this week", works on the first run) and the star pool
# (GitHubSource._pool: snapshots of the most-starred active repos, a rate from the second day on).
HOT_MIN_PER_DAY = 200.0  # stars/day; where the lens's velocity component is full (lens._velocity: per_day / 200 * 15)
HOT_ACCEL = 2.0  # and at least this many times the repo's lifetime average, the factor the surge watch uses
HOT_REEMIT_DAYS = 7  # one dated item per repo per this many days; in between the same item is refreshed
WATCH_DAYS = 14


def star_key(item: RawItem) -> str:
    """Snapshot key for a GitHub item; matches normalize.canonical_key (gh:owner/repo)."""
    return f"gh:{item.external_id.split('#', 1)[0].lower()}"


def snapshot_stars(store, items: list[RawItem], ts: datetime | None = None) -> None:
    """Record a star snapshot for each GitHub item (call after fetch). Surge and hot items are dated copies of
    a repo whose snapshot the source took itself."""
    for it in items:
        if it.source == "github" and "stars" in it.metrics and not (it.metrics.get("surge") or it.metrics.get("hot")):
            store.add_snapshot(star_key(it), "stars", it.metrics["stars"], ts)


def stars_per_day(it: RawItem, store, now: datetime) -> float:
    """Star velocity: the rate a surge / hot item was emitted for, else from 48h of snapshots; falls back to
    the lifetime average (stars / repo age)."""
    for k in ("stars_per_day_24h", "stars_per_day"):
        if it.metrics.get(k) is not None:
            return float(it.metrics[k])
    if store is not None:
        v = store.velocity(star_key(it), "stars", hours=48, now=now)
        if v is not None:
            return max(0.0, v)
    age_days = max(1 / 24, (now - aware(it.published_at)).total_seconds() / 86400)
    return it.metrics["stars"] / age_days


def remember_created(store, key: str, created: datetime) -> None:
    """Keep a repo's creation date (metric 'created', written once): the trending page does not carry it."""
    if store.conn.execute("SELECT 1 FROM metric_snapshots WHERE key=? AND metric='created' LIMIT 1", (key,)).fetchone() is None:
        store.add_snapshot(key, "created", aware(created).timestamp(), created)


def created_of(store, full_name: str) -> datetime | None:
    """When a repo was created, if the pool / a lookup remembered it or the new-repo search holds it."""
    row = store.conn.execute("SELECT value FROM metric_snapshots WHERE key=? AND metric='created' LIMIT 1",
                             (f"gh:{full_name.lower()}",)).fetchone()
    if row:
        return from_epoch(row[0])
    row = store.conn.execute("SELECT published_at FROM raw_items WHERE source='github' AND external_id=?",
                             (full_name,)).fetchone()  # a base item's published_at is the repo's created_at
    return aware(datetime.fromisoformat(row[0])) if row else None


def star_rate(store, key: str, hours: float, now: datetime, min_span_hours: float) -> float | None:
    """store.velocity over the last `hours`, once the snapshots in that window span `min_span_hours`: two
    snapshots an hour apart would turn +20 stars into 480 a day."""
    row = store.conn.execute(
        "SELECT MIN(ts) FROM metric_snapshots WHERE key=? AND metric='stars' AND ts>=? AND ts<=?",
        (key, (now - timedelta(hours=hours)).astimezone(timezone.utc).isoformat(),
         now.astimezone(timezone.utc).isoformat())).fetchone()
    if not row or not row[0]:
        return None
    if (now - aware(datetime.fromisoformat(row[0]))).total_seconds() < min_span_hours * 3600:
        return None
    return store.velocity(key, "stars", hours=hours, now=now)


@dataclass
class HotRule:
    min_per_day: float = HOT_MIN_PER_DAY
    accel: float = HOT_ACCEL
    watch_days: int = WATCH_DAYS
    reemit_days: float = HOT_REEMIT_DAYS

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "HotRule":
        return cls(min_per_day=float(cfg.get("hot_min_per_day", HOT_MIN_PER_DAY)),
                   accel=float(cfg.get("hot_accel", HOT_ACCEL)),
                   watch_days=int(cfg.get("watch_days", WATCH_DAYS)),
                   reemit_days=float(cfg.get("hot_reemit_days", HOT_REEMIT_DAYS)))


def hot_item(store, base: RawItem, signal: str, rates: dict[str, float], now: datetime, rule: HotRule,
             created: datetime | None, extra: dict[str, Any] | None = None) -> RawItem | None:
    """The dated item for a repo that is hot now, or None when it is not.

    `base`: the repo as _to_item() builds it. `signal`: who measured ("trending" / "pool"); `rates`: its
    stars/day figures ("trending_7d", "pool_24h", …). `created`: None when nobody could tell (the trending
    page without a token) — then only the absolute rate decides.
    Hot = fastest of `rates` >= rule.min_per_day, the repo older than rule.watch_days (younger ones belong to
    the new-repo search and the surge watch), and that rate >= rule.accel x the repo's lifetime average.

    Re-emit rule: a repo gets one item per rule.reemit_days ("owner/repo#hot-YYYYMMDD", published_at = the
    moment it was first flagged). While that item is younger, a repo that is still hot refreshes it in place:
    same id, so the stored row keeps its published_at; the other signal's figures stay next to the new ones.
    Every item of a repo has the repo's URL, hence one canonical key (gh:owner/repo) and one event however
    long it stays hot and whichever signal saw it."""
    rate = max(rates.values(), default=0.0)
    if rate < rule.min_per_day:
        return None
    stars = int(base.metrics.get("stars") or 0)
    avg = None
    if created is not None:
        age = (now - aware(created)).total_seconds() / 86400
        if age <= rule.watch_days:
            return None
        avg = stars / age
        if rate < rule.accel * avg:
            return None
    name = base.external_id
    ext, published, kept = f"{name}#hot-{now:%Y%m%d}", now, {}
    row = store.conn.execute(
        "SELECT external_id, published_at, metrics FROM raw_items WHERE source='github' AND external_id >= ?"
        " AND external_id < ? ORDER BY published_at DESC LIMIT 1", (f"{name}#hot-", f"{name}#hot.")).fetchone()
    if row and (now - aware(datetime.fromisoformat(row[1]))).total_seconds() < rule.reemit_days * 86400:
        ext, published, kept = row[0], aware(datetime.fromisoformat(row[1])), json.loads(row[2] or "{}")
    # what the other signal reported earlier in this episode stays; this signal's figures are replaced
    desc = (base.text or "").split("\n", 1)[0]
    m = dict(base.metrics, hot=True, description=desc)  # repo_topics.py reads the project's own words here
    if signal != "trending":
        m.update({k: kept[k] for k in ("stars_week", "stars_today", "trending") if kept.get(k)})
    m.update({k: v for k, v in (extra or {}).items() if v})
    for k in ("homepage", "topics"):  # the trending page alone knows neither
        if not m.get(k) and kept.get(k):
            m[k] = kept[k]
    m["rates"] = {**{k: v for k, v in (kept.get("rates") or {}).items() if not k.startswith(signal)},
                  **{k: round(v, 1) for k, v in rates.items()}}
    m["stars_per_day"] = round(max(m["rates"].values()), 1)
    if avg is not None:
        m["stars_per_day_avg"] = round(avg, 1)
        m["created_at"] = aware(created).isoformat()
    # The title is mostly the repo's own words (name, numbers, description) and few of ours: cluster() merges
    # titles that overlap by 60%, and a title that is mostly template (see _surge_item) makes unrelated repos
    # overlap. With these phrases two repos of one owner without a description still share under half.
    bits = []
    if m.get("stars_week"):
        bits.append(f"周涨 {m['stars_week']:,} 星")
    if m.get("stars_today"):
        bits.append(f"今日 +{m['stars_today']:,}")
    if (pool := max((v for k, v in m["rates"].items() if k.startswith("pool")), default=0.0)) >= rule.min_per_day:
        bits.append(f"日均约 +{pool:,.0f}")
    if not bits:
        bits.append(f"日均约 +{m['stars_per_day']:,.0f}")
    facts = (f"建仓于 {aware(created):%Y-%m-%d}，" if created is not None else "") + f"当前 {stars:,} star"
    if avg is not None:
        facts += f"，历史均值 {avg:,.0f}/天，现在约 {m['stars_per_day']:,.0f}/天"
    lines = [desc, facts + "。"]
    ranks = [f"{zh}第 {m['trending'][p]}" for p, zh in (("daily", "日榜"), ("weekly", "周榜"), ("monthly", "月榜"))
             if (m.get("trending") or {}).get(p)]
    if ranks:
        lines.append(f"GitHub Trending {'、'.join(ranks)}。")
    if m.get("homepage"):
        lines.append(f"主页 {m['homepage']}")
    return base.model_copy(update={
        "external_id": ext,
        "title": f"🔥 {name} {'、'.join(bits)}" + (f"｜{desc[:160]}{'…' if len(desc) > 160 else ''}" if desc else ""),
        "text": "\n".join(x for x in lines if x), "published_at": published, "metrics": m})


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
        # star pool (needs GITHUB_TOKEN, like the surge watch): the most-starred repos pushed to lately
        self.pool: bool = bool(cfg.get("pool", True))
        self.pool_min_stars: int = int(cfg.get("pool_min_stars", 20000))
        self.pool_topic_min_stars: int = int(cfg.get("pool_topic_min_stars", 1000))
        self.pool_per_page: int = int(cfg.get("pool_per_page", 100))
        self.pool_pushed_days: int = int(cfg.get("pool_pushed_days", 7))
        self.pool_min_span_hours: float = float(cfg.get("pool_min_span_hours", 12))
        self.hot = HotRule.from_config(cfg)
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        self.client = make_client(client)
        self.store = store
        self.clock = lambda: datetime.now(timezone.utc)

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
            if self.pool:
                hot = self._pool(self.clock())
                self._readmes(hot)
                items.update({it.external_id: it for it in hot})
        return list(items.values())

    # --- star pool: repos of any age, watched for a rate the creation-date search cannot see ---
    def pool_queries(self, now: datetime) -> list[str]:
        pushed = f"pushed:>{(now - timedelta(days=self.pool_pushed_days)):%Y-%m-%d}"
        return [f"stars:>{self.pool_min_stars} {pushed}"] + \
               [f"topic:{t} stars:>{self.pool_topic_min_stars} {pushed}" for t in self.topics]

    def _pool(self, now: datetime) -> list[RawItem]:
        """First page (by stars) of the repos pushed to lately, overall and per configured topic: a star
        snapshot of each every run, and a hot item for those whose 24h or 7d rate passes the hot rule."""
        repos: dict[str, dict] = {}
        for q in self.pool_queries(now):
            try:
                resp = self.client.get(f"{API}/search/repositories", headers=self._headers(),
                                       params={"q": q, "sort": "stars", "order": "desc", "per_page": self.pool_per_page})
                resp.raise_for_status()
                found = resp.json().get("items", [])
            except (httpx.HTTPError, ValueError) as e:  # the pool is an extra: never lose the run's new repos
                log.warning("github pool %r: %s", q, type(e).__name__)
                continue
            for r in found:
                if r.get("full_name") and r.get("created_at"):
                    repos.setdefault(r["full_name"], r)
        out = []
        for r in repos.values():
            it = self._to_item(r)
            key = star_key(it)
            created = aware(it.published_at)
            remember_created(self.store, key, created)
            self.store.add_snapshot(key, "stars", it.metrics["stars"], now)
            rates = {f"pool_{label}": v for label, hours in (("24h", 24), ("7d", 168))
                     if (v := star_rate(self.store, key, hours, now, self.pool_min_span_hours)) is not None}
            hot = hot_item(self.store, it, "pool", rates, now, self.hot, created, {"homepage": r.get("homepage")})
            if hot is not None:
                out.append(hot)
        return out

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
                ratio = self._readme_zh(it.external_id.split("#", 1)[0])  # a hot item is "owner/repo#hot-…"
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
