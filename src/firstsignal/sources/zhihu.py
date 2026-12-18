"""知乎：热榜（board 国内热点）+ 专栏文章（board 科技应用）。

Login-free endpoints only:
  - api.zhihu.com/topstory/hot-lists/total   (the app's hot list; the www v3 one needs login)
  - zhuanlan.zhihu.com/api/columns/<id>/articles
Topic feeds, search, member pages and per-domain hot lists all require login (+ x-zse signatures on web).
知乎 flags an IP as "unhuman" after ~15 quick requests and then 403s everything for a while, so: the hot list at
most every 2h, columns every few hours with pauses, and a 6h cooldown the moment we see need_login/unhuman.
Optional ZHIHU_COOKIE (a throwaway account's cookie, self-use only) is sent as-is if set.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, cooldown_left, from_epoch, is_due, make_client, set_cooldown
from .base import Source, SourceSkipped, register
from .cn_hot import _HotList, _walk
from .global_news import _channel_list

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
COOLDOWN_KEY = "cooldown:zhihu"
_HEAT = re.compile(r"([\d.]+)\s*(万|亿)?\s*热度")


def _headers() -> dict[str, str]:
    h = {"User-Agent": os.environ.get("FS_BROWSER_UA", UA), "Accept": "application/json, text/plain, */*"}
    if os.environ.get("ZHIHU_COOKIE"):
        h["Cookie"] = os.environ["ZHIHU_COOKIE"]
    return h


def _flagged(resp: httpx.Response) -> bool:
    return resp.status_code in (401, 403) and any(k in resp.text for k in ("need_login", "unhuman", "请求参数异常"))


def _heat(text: str | None) -> float:
    m = _HEAT.search(text or "")
    if not m:
        return 0.0
    return float(m.group(1)) * {"万": 1e4, "亿": 1e8}.get(m.group(2) or "", 1)


def web_url(api_url: str, kind: str = "", oid: Any = None) -> str:
    """api.zhihu.com/questions/1 → www.zhihu.com/question/1; articles → zhuanlan.zhihu.com/p/…"""
    m = re.search(r"/(questions|articles|answers)/(\d+)", api_url or "")
    kind, oid = (m.group(1), m.group(2)) if m else (kind, oid)
    if kind.startswith("article"):
        return f"https://zhuanlan.zhihu.com/p/{oid}"
    if kind.startswith("answer"):
        return f"https://www.zhihu.com/answer/{oid}"
    return f"https://www.zhihu.com/question/{oid}" if oid else (api_url or "https://www.zhihu.com/hot")


class _ZhihuMixin:
    store: Any
    client: httpx.Client
    cooldown_hours: float

    def _get(self, url: str, **kw) -> Any:
        left = cooldown_left(self.store, COOLDOWN_KEY)
        if left:
            raise SourceSkipped(f"知乎风控冷却中（还剩 {left / 3600:.1f}h）")
        resp = self.client.get(url, headers=_headers(), **kw)
        if _flagged(resp):
            set_cooldown(self.store, COOLDOWN_KEY, self.cooldown_hours)
            raise SourceSkipped(f"知乎风控（{resp.status_code}），冷却 {self.cooldown_hours:g}h")
        resp.raise_for_status()
        return resp.json()


@register
class ZhihuHotSource(_ZhihuMixin, _HotList):
    """知乎热榜（App 接口，免登录）"""
    name, site = "zhihu_hot", "知乎热榜"
    limit = 50

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None, store=None):
        super().__init__(config, client)
        cfg = config or {}
        self.store = store
        self.every_hours = float(cfg.get("every_hours", 2))
        self.cooldown_hours = float(cfg.get("cooldown_hours", 6))

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        if not is_due(self.store, "zhihu_hot:last", self.every_hours, now):
            return []
        d = self._get("https://api.zhihu.com/topstory/hot-lists/total", params={"limit": self.limit})
        out, seen = [], set()
        for row in _walk(d, lambda o: isinstance(o.get("target"), dict) and o["target"].get("title")):
            t = row["target"]
            url = web_url(t.get("url", ""), t.get("type", ""), t.get("id"))
            if url in seen:
                continue
            seen.add(url)
            out.append(self._item(
                len(out) + 1, t["title"], url, now, text=t.get("excerpt") or "",
                heat=_heat(row.get("detail_text")), ext=f"zhihu:{t.get('id')}:{now.strftime('%Y%m%d')}",
                answers=t.get("answer_count"), followers=t.get("follower_count"),
                # snapshot semantics like the other hot lists: "hot today" matters, not when the question was asked
                question_created=from_epoch(t["created"]).isoformat() if t.get("created") else None))
            if len(out) >= self.limit:
                break
        if self.store is not None:
            self.store.add_snapshot("zhihu_hot:last", "ts", now.timestamp(), now)
        return out


@register
class ZhihuColumnsSource(_ZhihuMixin, Source):
    """知乎专栏新文章；名单放 data/zhihu_columns.txt：每行「专栏ID [板块]  # 备注」（zhuanlan.zhihu.com/<ID>）"""

    name = "zhihu_columns"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None, store=None):
        cfg = config or {}
        self.columns = _channel_list(cfg, "columns", "columns_file")
        self.every_hours = float(cfg.get("every_hours", 4))
        self.per_run = int(cfg.get("per_run", 6))
        self.pause = float(cfg.get("pause_seconds", 3))
        self.cooldown_hours = float(cfg.get("cooldown_hours", 6))
        self.store = store
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.columns:
            raise SourceSkipped("zhihu_columns: no columns configured")
        now, out, done = datetime.now(timezone.utc), [], 0
        for c in self.columns:
            col, key = c["name"], f"zhihu_col:{c['name']}"
            if done >= self.per_run or not is_due(self.store, key, self.every_hours, now):
                continue
            if done:
                time.sleep(self.pause)
            done += 1
            try:
                d = self._get(f"https://zhuanlan.zhihu.com/api/columns/{col}/articles", params={"limit": 10})
            except httpx.HTTPError:
                continue  # a renamed/deleted column must not sink the rest
            if self.store is not None:
                self.store.add_snapshot(key, "ts", now.timestamp(), now)
            for a in d.get("data") or []:
                ts = from_epoch(a.get("created") or a.get("updated") or now.timestamp())
                if ts < aware(since):
                    continue
                out.append(RawItem(
                    source=self.name, layer=self.layer, external_id=f"zhihu_p:{a.get('id')}",
                    url=a.get("url") or web_url("", "article", a.get("id")),
                    title=(a.get("title") or "").strip()[:200],
                    text=re.sub(r"<[^>]+>", "", a.get("excerpt") or "")[:800],
                    author=(a.get("author") or {}).get("name") or col, published_at=ts,
                    metrics={"column": col, "likes": a.get("voteup_count"), "comments": a.get("comment_count"),
                             **({"board": c["board"]} if c.get("board") else {})}))
        return out
