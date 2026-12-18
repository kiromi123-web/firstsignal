"""Mainland China public hot lists and newsflashes (board: 国内热点).

Only public, login-free list endpoints each site's own front page uses, polled hourly at most.
Deliberately NOT included: per-user content, comments, search scraping, or anything behind login/anti-bot
(微博 403, 知乎 401, 雪球 cookie, 小红书/抖音 content) — see the README's source policy.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import quote

import httpx

from ..models import RawItem
from ._http import from_epoch, make_client
from .base import Source, register
from .rss import RSSSource

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
      "Accept": "application/json, text/plain, */*"}
CST = timezone(timedelta(hours=8))


def _hid(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _walk(obj: Any, pred: Callable[[dict], bool]):
    """Yield dicts anywhere in a JSON tree that satisfy pred (layouts of these endpoints shift often)."""
    if isinstance(obj, dict):
        if pred(obj):
            yield obj
        for v in obj.values():
            yield from _walk(v, pred)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, pred)


class _HotList(Source):
    layer = "hype"
    board = "cn"
    site = ""
    limit = 30

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.limit = int(cfg.get("limit", self.limit))
        self.client = make_client(client)

    def _get(self, url: str, **kw) -> Any:
        resp = self.client.get(url, headers=UA, **kw)
        resp.raise_for_status()
        return resp.json()

    def _item(self, rank: int, title: str, url: str, now: datetime, *, text: str = "", heat: float = 0,
              published: datetime | None = None, ext: str | None = None, **metrics) -> RawItem:
        # Hot lists are snapshots: one item per title per day; position decides the heat bonus.
        rank_heat = max(0.0, 15 - rank * 0.5)
        return RawItem(
            source=self.name, layer=self.layer, url=url, title=title.strip()[:200], text=text[:600],
            external_id=ext or _hid(self.name, title.strip(), now.astimezone(CST).strftime("%Y%m%d")),
            published_at=published or now,
            metrics={"site": self.site, "rank": rank, "hot": heat, "heat": round(rank_heat, 1), **metrics},
        )


@register
class BaiduHotSource(_HotList):
    """百度热搜 实时榜"""
    name, site = "baidu_hot", "百度热搜"

    def fetch(self, since: datetime) -> list[RawItem]:
        now, out = datetime.now(timezone.utc), []
        d = self._get("https://top.baidu.com/api/board", params={"platform": "wise", "tab": "realtime"})
        seen = set()
        for x in _walk(d, lambda o: isinstance(o.get("word"), str) and isinstance(o.get("url"), str)):
            if x["word"] in seen:
                continue
            seen.add(x["word"])
            out.append(self._item(len(out) + 1, x["word"], x["url"], now, text=x.get("desc") or "",
                                  heat=float(x.get("hotScore") or 0), pinned=bool(x.get("isTop"))))
            if len(out) >= self.limit:
                break
        return out


@register
class BilibiliHotSource(_HotList):
    """B 站 综合热门视频"""
    name, site = "bilibili_hot", "B站热门"

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        d = self._get("https://api.bilibili.com/x/web-interface/popular", params={"ps": self.limit, "pn": 1})
        out = []
        for i, v in enumerate((d.get("data") or {}).get("list") or [], 1):
            st = v.get("stat") or {}
            out.append(self._item(i, v.get("title", ""), f"https://www.bilibili.com/video/{v.get('bvid')}", now,
                                  text=f"{v.get('tname', '')} · UP {(v.get('owner') or {}).get('name', '')} · {v.get('desc', '')}",
                                  heat=float(st.get("view") or 0), published=from_epoch(v["pubdate"]) if v.get("pubdate") else None,
                                  ext=f"bili:{v.get('bvid')}", views=st.get("view"), likes=st.get("like"),
                                  comments=st.get("reply"), category=v.get("tname")))
        return out


@register
class DouyinHotSource(_HotList):
    """抖音 热榜（话题词）"""
    name, site = "douyin_hot", "抖音热榜"

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        d = self._get("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/")
        out = []
        for i, w in enumerate((d.get("word_list") or [])[: self.limit], 1):
            word = w.get("word") or ""
            out.append(self._item(i, word, "https://www.douyin.com/search/" + quote(word),
                                  now, heat=float(w.get("hot_value") or 0)))
        return out


@register
class ToutiaoHotSource(_HotList):
    """今日头条 热榜"""
    name, site = "toutiao_hot", "头条热榜"

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        d = self._get("https://www.toutiao.com/hot-event/hot-board/", params={"origin": "toutiao_pc"})
        out = []
        for i, x in enumerate((d.get("data") or [])[: self.limit], 1):
            out.append(self._item(i, x.get("Title", ""), (x.get("Url") or "").split("?")[0], now,
                                  heat=float(x.get("HotValue") or 0), ext=f"tt:{x.get('ClusterId')}:{now.astimezone(CST):%Y%m%d}",
                                  label=x.get("Label")))
        return out


@register
class JuejinHotSource(_HotList):
    """掘金 技术文章热榜"""
    name, site, layer, board = "juejin_hot", "掘金", "discussion", "tech"

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        d = self._get("https://api.juejin.cn/content_api/v1/content/article_rank", params={"category_id": 1, "type": "hot"})
        out = []
        for i, x in enumerate((d.get("data") or [])[: self.limit], 1):
            c, cnt = x.get("content") or {}, x.get("content_counter") or {}
            out.append(self._item(i, c.get("title", ""), f"https://juejin.cn/post/{c.get('content_id')}", now,
                                  text=c.get("brief") or "", heat=float(cnt.get("hot_rank") or 0),
                                  ext=f"jj:{c.get('content_id')}", views=cnt.get("view"), likes=cnt.get("like")))
        return out


@register
class WallstreetcnLiveSource(_HotList):
    """华尔街见闻 7×24 全球快讯"""
    name, site, layer = "wallstcn_live", "华尔街见闻", "fact"
    limit = 40

    def fetch(self, since: datetime) -> list[RawItem]:
        d = self._get("https://api-one-wscn.awtmt.com/apiv1/content/lives",
                      params={"channel": "global-channel", "limit": self.limit})
        out = []
        for x in (d.get("data") or {}).get("items") or []:
            ts = from_epoch(x["display_time"]) if x.get("display_time") else datetime.now(timezone.utc)
            if ts < since:
                continue
            text = re.sub(r"<[^>]+>", "", x.get("content_text") or x.get("content") or "").strip()
            title = (x.get("title") or "").strip() or text.split("。")[0][:80]
            imp = int(x.get("score") or 1)  # 1 normal, 2 important
            out.append(RawItem(source=self.name, layer=self.layer, external_id=f"wscn:{x['id']}",
                               url=x.get("uri") or f"https://wallstreetcn.com/livenews/{x['id']}",
                               title=title, text=text[:800], published_at=ts,
                               metrics={"site": self.site, "important": imp >= 2, "heat": 10.0 if imp >= 2 else 3.0}))
        return out


@register
class ThePaperHotSource(_HotList):
    """澎湃新闻 热榜"""
    name, site, layer = "thepaper_hot", "澎湃新闻", "fact"

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        d = self._get("https://cache.thepaper.cn/contentapi/wwwIndex/rightSidebar")
        out = []
        for i, x in enumerate(((d.get("data") or {}).get("hotNews") or [])[: self.limit], 1):
            pub = from_epoch(x["pubTimeLong"] / 1000) if x.get("pubTimeLong") else None
            out.append(self._item(i, x.get("name", ""), f"https://www.thepaper.cn/newsDetail_forward_{x.get('contId')}",
                                  now, published=pub, ext=f"tp:{x.get('contId')}",
                                  comments=x.get("interactionNum"), likes=x.get("praiseTimes")))
        return out


@register
class CNTechNewsSource(RSSSource):
    """国内科技媒体 RSS：IT之家、少数派、虎嗅、量子位、InfoQ、开源中国、雷峰网、爱范儿、人人都是产品经理、小众软件、蓝点网、阮一峰周刊"""

    name = "cn_tech_news"
    layer = "discussion"
    board = "tech"
    DEFAULT_FEEDS = [
        {"url": "https://www.ithome.com/rss/", "max_items": 40},
        {"url": "https://sspai.com/feed", "max_items": 20},
        {"url": "https://rss.huxiu.com/", "max_items": 30},
        {"url": "https://www.qbitai.com/feed", "max_items": 20},        # 量子位（AI）
        {"url": "https://www.infoq.cn/feed", "max_items": 20},          # InfoQ 中文
        {"url": "https://www.oschina.net/news/rss", "max_items": 25},   # 开源中国
        {"url": "https://www.leiphone.com/feed", "max_items": 20},      # 雷峰网
        {"url": "https://www.ifanr.com/feed", "max_items": 20},         # 爱范儿
        {"url": "https://www.woshipm.com/feed", "max_items": 20},       # 人人都是产品经理（AI 产品拆解/运营）
        {"url": "https://www.appinn.com/feed/", "max_items": 15},       # 小众软件
        {"url": "https://www.landiannews.com/feed", "max_items": 20},   # 蓝点网
        {"url": "https://www.ruanyifeng.com/blog/atom.xml", "max_items": 3},  # 科技爱好者周刊
    ]

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = dict(config or {})
        cfg.setdefault("feeds", self.DEFAULT_FEEDS)
        cfg.setdefault("layer", self.layer)
        cfg["name"] = self.name
        super().__init__(cfg, client)
