"""Reddit via a third-party scraper on Apify (fatihtahta/reddit-scraper-search-fast), paid per saved post.

Stands in while Arctic Shift (reddit_arctic) has no fresh posts. Emits "reddit_arctic" items under the same
Reddit post ids, so the two sources can run side by side: a post seen by both is stored once.
Money: every run asks only for posts newer than the previous run, carries a hard charge limit, and stops
for the day at `daily_usd` (UTC). Self-use only: drop it before any commercial use, like reddit_arctic.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..storage import Store
from ._http import aware, cooldown_left, from_epoch, is_due, last_ts, make_client, parse_iso, set_cooldown
from .base import Source, SourceSkipped, register

log = logging.getLogger("firstsignal.reddit_apify")

API = "https://api.apify.com/v2"
ACTOR = "fatihtahta~reddit-scraper-search-fast"
KEY = "reddit_apify"
# Where the >= 50 leads of 2026-12-15..17 came from, hourly; small founder subs once a day.
DEFAULT_GROUPS = [
    {"name": "daily", "subreddits": ["startups", "Entrepreneur", "indiehackers", "nocode"],
     "every_hours": 24, "max_posts": 30},
    {"name": "hourly", "subreddits": ["SideProject", "SaaS", "microsaas", "EntrepreneurRideAlong"],
     "every_hours": 1, "max_posts": 100},
]
_ACTIVE = {"READY", "RUNNING", "TIMING-OUT", "ABORTING"}


@register
class RedditApifySource(Source):
    """Reddit 新帖（经 Apify 上的第三方爬虫，按条付费，有每日花费上限；仅自用）"""

    name = "reddit_apify"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None, token: str | None = None):
        cfg = config or {}
        self.token = token if token is not None else os.environ.get("APIFY_TOKEN", "")
        self.groups: list[dict[str, Any]] = cfg.get("groups", DEFAULT_GROUPS)
        self.daily_usd: float = float(cfg.get("daily_usd", 1.20))
        self.usd_per_post: float = float(cfg.get("usd_per_post", 0.00149))
        self.min_chars: int = int(cfg.get("min_chars", 40))
        self.wait_seconds: float = float(cfg.get("wait_seconds", 240))
        self.poll_seconds: float = float(cfg.get("poll_seconds", 5))
        self.store = store
        self.client = make_client(client, timeout=60.0)

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        resp = self.client.request(method, f"{API}/{path}", headers={"Authorization": f"Bearer {self.token}"}, **kw)
        resp.raise_for_status()
        return resp.json()

    # ── spend ledger: the charge limit is booked before a run starts and corrected afterwards, so a run cut
    #    short by a crash or a deploy still counts against the day ──
    def _book(self, usd: float, now: datetime) -> None:
        if self.store is not None:
            self.store.add_snapshot(KEY, "usd", usd, now)

    def spent_today(self, now: datetime) -> float:
        if self.store is None:
            return 0.0
        row = self.store.conn.execute("SELECT SUM(value) FROM metric_snapshots WHERE key=? AND metric='usd' AND ts>=?",
                                      (KEY, f"{now:%Y-%m-%d}")).fetchone()
        return float(row[0] or 0.0)

    def _run(self, group: dict[str, Any], start: datetime, now: datetime) -> list[dict]:
        subs, per_sub = group["subreddits"], int(group.get("max_posts", 12))
        limit = min((len(subs) * per_sub + 1) * self.usd_per_post, self.daily_usd - self.spent_today(now))
        body = {"urls": [f"https://www.reddit.com/r/{s}/new/" for s in subs], "sort": "new", "maxPosts": per_sub,
                "dateFrom": f"{start:%Y-%m-%dT%H:%M:%SZ}", "forceSortNewForTimeFilteredRuns": True,
                "excludePinned": True, "scrapeComments": False}
        run = self._call("POST", f"acts/{ACTOR}/runs", json=body,
                         params={"maxTotalChargeUsd": f"{limit:.5f}", "timeout": int(self.wait_seconds)})["data"]
        self._book(limit, now)
        deadline = time.monotonic() + self.wait_seconds + 30
        while run["status"] in _ACTIVE:
            if time.monotonic() > deadline:
                self._call("POST", f"actor-runs/{run['id']}/abort")
                raise RuntimeError("apify run did not finish in time")
            time.sleep(self.poll_seconds)
            run = self._call("GET", f"actor-runs/{run['id']}")["data"]
        rows = self._call("GET", f"datasets/{run['defaultDatasetId']}/items", params={"clean": "1"})
        # usageTotalUsd lags behind the charge events right after a run: trust whichever is higher
        cost = max(len(rows) * self.usd_per_post, float(run.get("usageTotalUsd") or 0.0))
        self._book(cost - limit, now)
        if run["status"] != "SUCCEEDED":
            raise RuntimeError(f"apify run {run['status']}")
        log.info("reddit_apify %s: %d posts, $%.4f, today $%.3f of $%.2f", group.get("name"), len(rows), cost,
                 self.spent_today(now), self.daily_usd)
        return rows

    def _item(self, p: dict) -> RawItem | None:
        title, body = (p.get("title") or "").strip(), (p.get("body") or "").strip()
        if p.get("kind") != "post" or not p.get("id") or not p.get("created_utc"):
            return None
        if p.get("over_18") or p.get("stickied") or p.get("is_deleted_or_removed"):
            return None
        if body in ("[removed]", "[deleted]"):
            body = ""
        if len(title) + len(body) < self.min_chars:
            return None
        pid = str(p["id"]).removeprefix("t3_")
        link, permalink = p.get("url_overridden_by_dest") or "", p.get("permalink") or f"/comments/{pid}"
        return RawItem(
            source="reddit_arctic", layer=self.layer, external_id=pid,
            url=permalink if permalink.startswith("http") else "https://www.reddit.com" + permalink,
            title=title[:300], text=body[:1500], author=p.get("author"), published_at=parse_iso(p["created_utc"]),
            metrics={"subreddit": p.get("subreddit"), "score": p.get("score"), "num_comments": p.get("num_comments"),
                     "flair": p.get("flair"), "via": "apify",
                     **({"linked_url": link} if link.startswith("http") and "reddit.com" not in link
                        and "redd.it" not in link else {})})

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.token:
            raise SourceSkipped("reddit_apify: APIFY_TOKEN not set")
        now = datetime.now(timezone.utc)
        left = cooldown_left(self.store, KEY, now)
        if left > 0:
            raise SourceSkipped(f"Apify 拒绝运行（额度用完或 token 失效），{left / 3600:.1f} 小时后再试")
        out: dict[str, RawItem] = {}
        errors: list[str] = []
        for g in self.groups:
            key, every = f"{KEY}:{g['name']}", float(g.get("every_hours", 1))
            if not is_due(self.store, key, every, now):
                continue
            if self.daily_usd - self.spent_today(now) < 5 * self.usd_per_post:
                if not out:
                    raise SourceSkipped(f"reddit_apify: 今天的花费已到上限 ${self.daily_usd:.2f}（UTC 0 点重置）")
                break
            # start where the last good run began: posts are listed at once, and every overlap is paid for twice
            last = last_ts(self.store, key)
            start = max(aware(since), now - timedelta(hours=24), from_epoch(last) if last else now - timedelta(hours=24))
            try:
                rows = self._run(g, start, now)
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (401, 402, 403):
                    set_cooldown(self.store, KEY, 6, now)
                    if not out:
                        raise SourceSkipped(f"Apify 拒绝运行（HTTP {e.response.status_code}：额度用完或 token 失效）") from None
                    break
                errors.append(f"{g['name']}: HTTP {e.response.status_code}")
                continue
            except (httpx.HTTPError, RuntimeError, ValueError, KeyError) as e:
                errors.append(f"{g['name']}: {type(e).__name__} {e}")
                continue
            if self.store is not None:
                self.store.add_snapshot(key, "ts", now.timestamp(), now)
            for it in map(self._item, rows):
                if it is not None:
                    out[it.external_id] = it
        if errors:
            if not out:
                raise RuntimeError("; ".join(errors)[:180])
            log.warning("reddit_apify: %s", "; ".join(errors)[:180])
        return list(out.values())
