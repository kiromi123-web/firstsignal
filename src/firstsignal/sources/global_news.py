"""More overseas sources: Google News, GDELT, Lobsters, DEV, Techmeme, arXiv, Telegram channels, YouTube channels.

All are official/public endpoints (RSS, documented JSON APIs, or t.me's public web preview) with no login.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote_plus

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, SourceSkipped, register
from .rss import RSSSource, parse_feed

_TAG = re.compile(r"<[^>]+>")
MEDIA = "{http://search.yahoo.com/mrss/}"


def _clean(s: str | None) -> str:
    return html.unescape(_TAG.sub(" ", s or "")).strip()


def google_news_url(query: str, lang: str = "en", days: int = 2) -> str:
    q = quote_plus(f"{query} when:{max(1, days)}d")
    if lang == "zh":
        return f"https://news.google.com/rss/search?q={q}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def google_news(client: httpx.Client, query: str, since: datetime, lang: str = "en", limit: int = 25,
                source_name: str = "google_news") -> list[RawItem]:
    days = max(1, (datetime.now(timezone.utc) - aware(since)).days + 1)
    resp = client.get(google_news_url(query, lang, days))
    resp.raise_for_status()
    out = []
    for e in parse_feed(resp.content)[:limit]:
        if not e["published"] or e["published"] < aware(since):
            continue
        # Google titles end with " - Publisher"
        title, _, pub = e["title"].rpartition(" - ")
        out.append(RawItem(source=source_name, layer="discussion", external_id=e["id"] or e["url"], url=e["url"],
                           title=(title or e["title"])[:240], text=_clean(e["text"])[:500], author=pub or None,
                           published_at=e["published"], metrics={"publisher": pub, "query": query, "lang": lang}))
    return out


@register
class GoogleNewsSource(Source):
    """Google News 新闻搜索（按关键词，中英文）"""

    name = "google_news"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.queries: list[dict[str, str]] = [q if isinstance(q, dict) else {"q": q} for q in cfg.get("queries", [
            {"q": '"AI" ("MRR" OR "revenue" OR "paying customers") startup', "lang": "en"},
            {"q": "AI 出海 收入", "lang": "zh"},
        ])]
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        out = []
        for q in self.queries:
            out += google_news(self.client, q["q"], since, q.get("lang", "en"))
        return out


_GDELT_LAST = [0.0]


def gdelt(client: httpx.Client, query: str, since: datetime, limit: int = 30) -> list[RawItem]:
    """GDELT DOC 2.0 article search. The API allows one request every 5 seconds."""
    wait = 5.5 - (time.time() - _GDELT_LAST[0])
    if wait > 0:
        time.sleep(wait)
    hours = max(1, int((datetime.now(timezone.utc) - aware(since)).total_seconds() // 3600))
    resp = client.get("https://api.gdeltproject.org/api/v2/doc/doc", timeout=30,
                      params={"query": query, "mode": "artlist", "format": "json", "maxrecords": limit,
                              "sort": "datedesc", "timespan": f"{min(hours, 24 * 7)}h"})
    _GDELT_LAST[0] = time.time()
    if resp.status_code == 429:
        return []
    resp.raise_for_status()
    try:
        arts = resp.json().get("articles") or []
    except ValueError:
        return []
    out = []
    for a in arts:
        try:
            ts = datetime.strptime(a["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            continue
        out.append(RawItem(source="gdelt", layer="discussion", external_id=a["url"], url=a["url"],
                           title=(a.get("title") or "")[:240], author=a.get("domain"), published_at=ts,
                           metrics={"domain": a.get("domain"), "country": a.get("sourcecountry"),
                                    "language": a.get("language"), "query": query}))
    return out


@register
class GdeltSource(Source):
    """GDELT 全球新闻库（按关键词，覆盖 100+ 语言媒体）"""

    name = "gdelt"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.queries: list[str] = cfg.get("queries", ['"AI agent" (revenue OR startup)'])
        self.client = make_client(client, timeout=30.0)

    def fetch(self, since: datetime) -> list[RawItem]:
        out = []
        for q in self.queries:
            out += gdelt(self.client, q, since)
        return out


@register
class LobstersSource(Source):
    """Lobsters 技术社区热门"""

    name = "lobsters"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        resp = self.client.get("https://lobste.rs/hottest.json")
        resp.raise_for_status()
        out = []
        for s in resp.json():
            ts = parse_iso(s["created_at"])
            if ts < aware(since):
                continue
            out.append(RawItem(source=self.name, layer=self.layer, external_id=s["short_id"],
                               url=s.get("url") or s["comments_url"], title=s["title"], text=_clean(s.get("description")),
                               author=(s.get("submitter_user") or {}).get("username") if isinstance(s.get("submitter_user"), dict) else s.get("submitter_user"),
                               published_at=ts,
                               metrics={"score": s.get("score"), "comments": s.get("comment_count"), "tags": s.get("tags"),
                                        "linked_url": s.get("url") or None}))
        return out


@register
class DevToSource(Source):
    """DEV Community 热门文章（可按标签）"""

    name = "devto"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.tags: list[str] = cfg.get("tags", ["ai", "saas", "startup", "sideprojects"])
        self.client = make_client(client)

    def search_tag(self, tag: str, since: datetime) -> list[RawItem]:
        resp = self.client.get("https://dev.to/api/articles", params={"tag": tag, "per_page": 30, "top": 2})
        resp.raise_for_status()
        out = []
        for a in resp.json():
            ts = parse_iso(a["published_at"])
            if ts < aware(since):
                continue
            out.append(RawItem(source=self.name, layer=self.layer, external_id=str(a["id"]), url=a["url"],
                               title=a["title"], text=a.get("description") or "", author=(a.get("user") or {}).get("username"),
                               published_at=ts, metrics={"likes": a.get("public_reactions_count"),
                                                         "comments": a.get("comments_count"), "tags": a.get("tag_list")}))
        return out

    def fetch(self, since: datetime) -> list[RawItem]:
        seen, out = set(), []
        for t in self.tags:
            for it in self.search_tag(t, since):
                if it.external_id not in seen:
                    seen.add(it.external_id)
                    out.append(it)
        return out


@register
class TechmemeSource(RSSSource):
    """Techmeme 科技头条聚合"""

    name = "techmeme"
    layer = "fact"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = dict(config or {})
        cfg.setdefault("feeds", ["https://www.techmeme.com/feed.xml"])
        cfg.setdefault("layer", self.layer)
        cfg["name"] = self.name
        super().__init__(cfg, client)


ATOM = "{http://www.w3.org/2005/Atom}"


def arxiv(client: httpx.Client, query: str, since: datetime, limit: int = 25) -> list[RawItem]:
    resp = client.get("https://export.arxiv.org/api/query", timeout=30,
                      params={"search_query": query, "sortBy": "submittedDate", "sortOrder": "descending",
                              "max_results": limit})
    resp.raise_for_status()
    out = []
    for e in ET.fromstring(resp.content).iter(f"{ATOM}entry"):
        ts = parse_iso((e.findtext(f"{ATOM}published") or "").strip())
        if ts < aware(since):
            continue
        url = (e.findtext(f"{ATOM}id") or "").strip()
        out.append(RawItem(source="arxiv", layer="primary", external_id=url, url=url,
                           title=re.sub(r"\s+", " ", e.findtext(f"{ATOM}title") or "").strip(),
                           text=re.sub(r"\s+", " ", e.findtext(f"{ATOM}summary") or "").strip()[:800],
                           author=", ".join(a.findtext(f"{ATOM}name") or "" for a in e.findall(f"{ATOM}author")[:3]),
                           published_at=ts, metrics={"query": query}))
    return out


@register
class ArxivSource(Source):
    """arXiv 最新论文（按检索式）"""

    name = "arxiv"
    layer = "primary"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.queries: list[str] = cfg.get("queries", ['cat:cs.AI AND abs:"agent"'])
        self.client = make_client(client, timeout=30.0)

    def fetch(self, since: datetime) -> list[RawItem]:
        out = []
        for q in self.queries:
            out += arxiv(self.client, q, since)
        return out


_TG_MSG = re.compile(r'<div class="tgme_widget_message[^"]*"[^>]*data-post="([^"]+)"(.*?)</time>', re.S)
_TG_TEXT = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
_TG_TIME = re.compile(r'<time datetime="([^"]+)"')
_TG_VIEWS = re.compile(r'<span class="tgme_widget_message_views">([^<]+)</span>')


_TG_AD = re.compile(r"(^|\s)#(AD|ad|Ad|广告|推广|赞助)\b|#广告|#推广")
_TG_TAGLINE = re.compile(r"^[\s#\w\u4e00-\u9fff]*$")


def _tg_title(text: str) -> str:
    """First line with real content: skip hashtag-only lines (#News #APP) and emoji/symbol lines."""
    for line in text.split("\n"):
        core = re.sub(r"#\S+", "", line).strip(" \t·|-—:：")
        if len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]", core)) >= 6:
            return core[:160]
    return re.sub(r"#\S+", "", text).strip()[:160] or text[:160]


def _tg_views(s: str) -> float:
    s = s.strip().upper()
    mul = 1000 if s.endswith("K") else 1_000_000 if s.endswith("M") else 1
    try:
        return float(s.rstrip("KM")) * mul
    except ValueError:
        return 0.0


def _channel_list(cfg: dict[str, Any], key: str, file_key: str) -> list[dict[str, str]]:
    """Channels from config and/or a private list file (one per line: `name [board]  # note`)."""
    out = [c if isinstance(c, dict) else {"name": str(c)} for c in cfg.get(key, [])]
    path = cfg.get(file_key)
    if path:
        from pathlib import Path
        f = Path(path)
        if not f.is_absolute():
            f = Path(os.environ.get("FS_DB", "data/firstsignal.db")).parent / f.name if not f.exists() else f
        if f.exists():
            for line in f.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    parts = line.split()
                    out.append({"name": parts[0], **({"board": parts[1]} if len(parts) > 1 else {})})
    return out


@register
class TelegramChannelsSource(Source):
    """Telegram 公开频道（t.me/s 网页预览，仅公开频道）"""

    name = "telegram"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.channels = _channel_list(cfg, "channels", "channels_file")
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.channels:
            raise SourceSkipped("telegram: no channels configured")
        out, errors = [], []
        for c in self.channels:
            ch = c["name"]
            try:
                resp = self.client.get(f"https://t.me/s/{ch}")
                resp.raise_for_status()
            except httpx.HTTPError as e:  # one dead channel must not sink the rest
                errors.append(f"{ch}: {type(e).__name__}")
                continue
            for post, body in _TG_MSG.findall(resp.text):
                tm = _TG_TIME.search(body)
                if not tm:
                    continue
                ts = parse_iso(tm.group(1))
                if ts < aware(since):
                    continue
                tx = _TG_TEXT.search(body)
                text = _clean(re.sub(r"<br\s*/?>", "\n", tx.group(1))) if tx else ""
                if not text:
                    continue
                vw = _TG_VIEWS.search(body)
                if _TG_AD.search(text):
                    continue  # sponsored posts
                out.append(RawItem(source=self.name, layer=self.layer, external_id=post, url=f"https://t.me/{post}",
                                   title=_tg_title(text), text=text[:1500], author=ch, published_at=ts,
                                   metrics={"channel": ch, "views": _tg_views(vw.group(1)) if vw else None,
                                            **({"board": c["board"]} if c.get("board") else {})}))
        if errors and len(errors) == len(self.channels):
            raise RuntimeError("all telegram channels failed: " + "; ".join(errors)[:180])
        return out


@register
class YouTubeChannelsSource(Source):
    """YouTube 频道新视频（官方 RSS）"""

    name = "youtube"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.channels = [{"name": c} if isinstance(c, str) else c for c in cfg.get("channel_ids", [])]
        self.channels += _channel_list(cfg, "_none", "channels_file")
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.channels:
            raise SourceSkipped("youtube: no channels configured")
        out, errors = [], []
        for c in self.channels:
            cid = c["name"]
            try:
                resp = self.client.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": cid})
                resp.raise_for_status()
                root = ET.fromstring(resp.content)
            except (httpx.HTTPError, ET.ParseError) as e:
                errors.append(f"{cid}: {type(e).__name__}")
                continue
            for e in root.iter(f"{ATOM}entry"):
                ts = parse_iso((e.findtext(f"{ATOM}published") or "").strip())
                if ts < aware(since):
                    continue
                link = e.find(f"{ATOM}link")
                url = link.get("href") if link is not None else ""
                desc = e.findtext(f"{MEDIA}group/{MEDIA}description") or ""
                views = e.find(f"{MEDIA}group/{MEDIA}community/{MEDIA}statistics")
                out.append(RawItem(source=self.name, layer=self.layer, external_id=(e.findtext(f"{ATOM}id") or url),
                                   url=url, title=(e.findtext(f"{ATOM}title") or "").strip(), text=desc[:800],
                                   author=e.findtext(f"{ATOM}author/{ATOM}name"), published_at=ts,
                                   metrics={"channel_id": cid, "views": int(views.get("views")) if views is not None else None,
                                            **({"board": c["board"]} if c.get("board") else {})}))
        if errors and len(errors) == len(self.channels):
            raise RuntimeError("all youtube channels failed: " + "; ".join(errors)[:180])
        return out


def hn_search(client: httpx.Client, query: str, since: datetime, limit: int = 30) -> list[RawItem]:
    resp = client.get("https://hn.algolia.com/api/v1/search_by_date",
                      params={"query": query, "tags": "story", "hitsPerPage": limit,
                              "numericFilters": f"created_at_i>{int(aware(since).timestamp())}"})
    resp.raise_for_status()
    out = []
    for h in resp.json().get("hits") or []:
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
        out.append(RawItem(source="hackernews", layer="discussion", external_id=str(h["objectID"]),
                           url=f"https://news.ycombinator.com/item?id={h['objectID']}", title=h.get("title") or "",
                           text=_clean(h.get("story_text"))[:600], author=h.get("author"),
                           published_at=datetime.fromtimestamp(h["created_at_i"], tz=timezone.utc),
                           metrics={"points": h.get("points"), "num_comments": h.get("num_comments"),
                                    "linked_url": h.get("url")}))
    return out


def github_search(client: httpx.Client, query: str, since: datetime, token: str = "", limit: int = 20) -> list[RawItem]:
    day = aware(since).strftime("%Y-%m-%d")
    headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})}
    resp = client.get("https://api.github.com/search/repositories", headers=headers,
                      params={"q": f"{query} pushed:>={day}", "sort": "stars", "order": "desc", "per_page": limit})
    resp.raise_for_status()
    out = []
    for r in resp.json().get("items") or []:
        out.append(RawItem(source="github", layer="primary", external_id=str(r["id"]), url=r["html_url"],
                           title=f"{r['full_name']}: {r.get('description') or ''}"[:240], text=r.get("description") or "",
                           author=(r.get("owner") or {}).get("login"), published_at=parse_iso(r["created_at"]),
                           metrics={"stars": r.get("stargazers_count"), "forks": r.get("forks_count"),
                                    "language": r.get("language"), "query": query}))
    return out


def v2ex_search(client: httpx.Client, query: str, since: datetime, limit: int = 20) -> list[RawItem]:
    resp = client.get("https://www.sov2ex.com/api/search",
                      params={"q": query, "size": limit, "sort": "created", "order": 0, "operator": "and"})
    resp.raise_for_status()
    out = []
    for h in resp.json().get("hits") or []:
        s = h.get("_source") or {}
        try:
            ts = parse_iso(s["created"]) if "T" in str(s.get("created", "")) else datetime.strptime(
                s["created"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(hours=8)))
        except (KeyError, ValueError):
            continue
        if ts < aware(since):
            continue
        out.append(RawItem(source="v2ex", layer="zh", external_id=str(s.get("id")),
                           url=f"https://www.v2ex.com/t/{s.get('id')}", title=s.get("title") or "",
                           text=(s.get("content") or "")[:600], author=s.get("member"), published_at=ts,
                           metrics={"replies": s.get("replies"), "node": s.get("node"), "query": query}))
    return out


def stable_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]
