"""GitHub Trending (the public page, daily + weekly, all languages): repos that take off long after creation.

The page says "19,558 stars this week" outright, so a hot repo is known on the first run, with no history of
our own. It is a web page, not an API: fetched with our own User-Agent at most once every `every_hours` (3;
the time of the last attempt is kept in metric_snapshots, a failed attempt counts too), two requests per
round. Parsing is strict: a row is kept only when its name, star count and "N stars today / this week" all
read cleanly and agree with each other, and a page where fewer than half of the rows do (or that has no rows
and does not say the list is empty) means the layout changed — the source is skipped for the run with that
reason (SourceSkipped, shown on the 信源 page) and emits nothing.

What makes a listed repo an item is decided in github.hot_item (rate, age, lifetime average, re-emit rule).
The page carries no creation date, topics or homepage: with GITHUB_TOKEN one search request fetches them for
all fast repos of the round at once. Without a token no API call is made; the age then comes from the store
if it knows the repo, and a repo of unknown age is judged on its rate alone. Items are emitted as source "github": same canonical key, lens and
card as every other item of the repo.
"""

from __future__ import annotations

import html
import math
import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import USER_AGENT, has_cjk, last_ts, make_client, parse_iso
from .base import Source, SourceSkipped, register
from .github import API, GitHubSource, HotRule, created_of, hot_item, remember_created

URL = "https://github.com/trending"
STATE_KEY = "github_trending:last"
PERIODS = {"daily": ("today", 1, "stars_today"), "weekly": ("this week", 7, "stars_week"),
           "monthly": ("this month", 30, None)}
LOOKUP_CHUNK = 20  # repos resolved per search request ("repo:a/b repo:c/d …")

_ARTICLE = re.compile(r"<article\b[^>]*>(.*?)</article>", re.S | re.I)
_HEADING = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.S | re.I)
_HREF = re.compile(r'href="/([^"/?#]+)/([^"/?#]+)"')
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_GAIN = re.compile(r"([\d,]+)\s+stars?\s+(today|this\s+week|this\s+month)", re.I)
_DESC = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
_LANG = re.compile(r'itemprop="programmingLanguage"[^>]*>([^<]{1,40})<')
_EMPTY = re.compile(r"don.{1,8}t have any trending repositories", re.I)
_TAG = re.compile(r"<[^>]+>")


class TrendingLayoutError(ValueError):
    """The page no longer looks like the trending list we know how to read."""


def _count(block: str, name: str, kind: str) -> int | None:
    """The number inside the row's own /owner/repo/stargazers (or /forks) link."""
    m = re.search(rf'href="/{re.escape(name)}/{kind}"[^>]*>(.*?)</a>', block, re.S | re.I)
    text = _TAG.sub("", m.group(1)).strip() if m else ""
    return int(text.replace(",", "")) if re.fullmatch(r"\d{1,3}(?:,\d{3})*|\d+", text) else None


def parse_trending(page: str, period: str) -> list[dict[str, Any]]:
    """Rows of a trending page, in page order: {full_name, rank, stars, forks, gain, description, language}.

    Raises TrendingLayoutError instead of guessing. A row whose pieces do not all parse, or whose gain is for
    another period or larger than its star count, is left out."""
    label = PERIODS[period][0]
    blocks = _ARTICLE.findall(page or "")
    if not blocks:
        if _EMPTY.search(page or ""):
            return []
        raise TrendingLayoutError("页面里没有仓库列表（<article> 一个都没找到）")
    rows, seen = [], set()
    for rank, block in enumerate(blocks, 1):
        head = _HEADING.search(block)
        link = _HREF.search(head.group(1)) if head else None
        name = f"{link.group(1)}/{link.group(2)}" if link else ""
        gain = _GAIN.search(_TAG.sub(" ", block))
        if not _NAME.fullmatch(name) or name.lower() in seen or gain is None:
            continue
        stars, forks = _count(block, name, "stargazers"), _count(block, name, "forks")
        n = int(gain.group(1).replace(",", ""))
        if stars is None or re.sub(r"\s+", " ", gain.group(2).lower()) != label or n > stars:
            continue
        seen.add(name.lower())
        desc = _DESC.search(block)
        lang = _LANG.search(block)
        rows.append({"full_name": name, "rank": rank, "stars": stars, "forks": forks or 0, "gain": n,
                     "description": re.sub(r"\s+", " ", html.unescape(_TAG.sub("", desc.group(1)))).strip() if desc else "",
                     "language": html.unescape(lang.group(1)).strip() if lang else None})
    if len(rows) < max(1, math.ceil(len(blocks) / 2)):
        raise TrendingLayoutError(f"{len(blocks)} 个条目里只读懂了 {len(rows)} 个")
    return rows


@register
class GitHubTrendingSource(Source):
    """GitHub Trending 日榜/周榜：建仓早已过两周、现在才涨星的老项目（公开页面，每 3 小时最多抓一次）"""

    name = "github_trending"
    layer = "fact"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None, store=None):
        cfg = config or {}
        self.periods: list[str] = [p for p in cfg.get("periods", ["daily", "weekly"]) if p in PERIODS]
        self.every_hours: float = float(cfg.get("every_hours", 3))
        self.rule = HotRule.from_config(cfg)
        self.token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        self.client = make_client(client)
        self.store = store
        self.clock = lambda: datetime.now(timezone.utc)
        self.requests = 0  # page fetches + API calls of the last fetch()
        # the repo → item mapping, API headers and README check are GitHubSource's; items are its items
        self._gh = GitHubSource({"readme_limit": cfg.get("readme_limit", 60)}, client=self.client,
                                token=self.token or "", store=store)

    def fetch(self, since: datetime) -> list[RawItem]:
        self.requests = 0
        if self.store is None:
            raise SourceSkipped("github_trending: 需要数据库来记住上次抓取时间（每 3 小时最多一次）")
        now = self.clock()
        last = last_ts(self.store, STATE_KEY)
        if last is not None and now.timestamp() - last < self.every_hours * 3600:
            return []
        # before the request: a page that fails is not asked again sooner than one that works
        self.store.add_snapshot(STATE_KEY, "ts", now.timestamp(), now)
        listed: dict[str, dict[str, Any]] = {}
        for period in self.periods:
            self.requests += 1
            resp = self.client.get(URL, params={"since": period},
                                   headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
            if resp.status_code != 200:
                raise SourceSkipped(f"GitHub Trending（{period}）返回 HTTP {resp.status_code}，本轮跳过")
            try:
                rows = parse_trending(resp.text, period)
            except TrendingLayoutError as e:
                raise SourceSkipped(f"GitHub Trending 页面结构变了（{period}：{e}），本轮跳过，不产出条目") from e
            _, days, gain_key = PERIODS[period]
            for row in rows:
                repo = listed.setdefault(row["full_name"], {**row, "rates": {}, "trending": {}})
                repo["rates"][f"trending_{days}d" if days > 1 else "trending_24h"] = row["gain"] / days
                repo["trending"][period] = row["rank"]
                if gain_key:
                    repo[gain_key] = row["gain"]
        for repo in listed.values():  # a star history of our own for everything the page lists
            self.store.add_snapshot(f"gh:{repo['full_name'].lower()}", "stars", repo["stars"], now)
        fast = [r for r in listed.values() if max(r["rates"].values()) >= self.rule.min_per_day]
        details = self._lookup([r["full_name"] for r in fast])  # also topics + homepage, which the page lacks
        out = []
        for repo in fast:
            name = repo["full_name"]
            detail = details.get(name.lower())
            created = created_of(self.store, name)
            base = self._gh._to_item(detail) if detail else self._row_item(repo, now)
            extra = {"trending": repo["trending"], "stars_week": repo.get("stars_week"),
                     "stars_today": repo.get("stars_today"), "homepage": (detail or {}).get("homepage")}
            hot = hot_item(self.store, base, "trending", repo["rates"], now, self.rule, created, extra)
            if hot is not None:
                out.append(hot)
        if self.token:
            self._gh._readmes(out)
        return out

    def _lookup(self, names: list[str]) -> dict[str, dict]:
        """Repo objects (created_at, topics, homepage) for `names`, one search request per LOOKUP_CHUNK.
        No token → no request (unauthenticated search is 10 a minute, and the new-repo search needs them)."""
        found: dict[str, dict] = {}
        if not self.token:
            return found
        for i in range(0, len(names), LOOKUP_CHUNK):
            q = " ".join(f"repo:{n}" for n in names[i:i + LOOKUP_CHUNK]) + " fork:true"
            self.requests += 1
            try:
                resp = self.client.get(f"{API}/search/repositories", headers=self._gh._headers(),
                                       params={"q": q, "per_page": 100})
                resp.raise_for_status()
                repos = resp.json().get("items", [])
            except (httpx.HTTPError, ValueError):
                continue  # age unknown this round: judged on the rate alone, like without a token
            for r in repos:
                if r.get("full_name") and r.get("created_at"):
                    found[r["full_name"].lower()] = r
                    remember_created(self.store, f"gh:{r['full_name'].lower()}", parse_iso(r["created_at"]))
        return found

    def _row_item(self, repo: dict[str, Any], now: datetime) -> RawItem:
        """The repo as the page alone describes it (no token, or a repo the pool already knows the age of)."""
        name, desc = repo["full_name"], repo.get("description") or ""
        return RawItem(source=self._gh.name, layer=self.layer, external_id=name, url=f"https://github.com/{name}",
                       title=f"{name}: {desc}".strip().rstrip(":"), text=desc, author=name.split("/")[0],
                       published_at=now,
                       metrics={"stars": repo["stars"], "forks": repo["forks"], "language": repo.get("language"),
                                "has_zh_readme": has_cjk(desc), "topics": []})
