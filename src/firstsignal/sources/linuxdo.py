"""linux.do: Discourse public RSS (今日热门 + 最新). JSON endpoints sit behind a Cloudflare challenge, RSS does not.

The site rate-limits bursts (8 feeds in a minute → 429 "Just a moment..."), so we read at most two feeds per run
and back off for a few hours when challenged. No challenge solving.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, cooldown_left, make_client, set_cooldown
from .base import Source, SourceSkipped, register

BASE = "https://linux.do"
DEFAULT_PATHS = ["/top.rss?period=daily", "/latest.rss"]
CF_SKIP = "linux.do 触发 Cloudflare 限流，冷却中"
COOLDOWN_KEY = "cooldown:linuxdo"
MAX_TEXT = 400
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
DC = "{http://purl.org/dc/elements/1.1/}"
_COUNTS = re.compile(r"(\d+)\s*个帖子\s*-\s*(\d+)\s*位参与者")
_TID = re.compile(r"(\d+)\s*$")


def _is_challenge(resp: httpx.Response) -> bool:
    if resp.status_code in (403, 429, 503):
        return True
    return resp.text.lstrip()[:200].lower().startswith(("<!doctype html", "<html"))


def _strip(html: str) -> str:
    html = re.sub(r"<small>.*?</small>|<a [^>]*>阅读完整话题</a>", " ", html, flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


@register
class LinuxDoSource(Source):
    """linux.do 今日热门 / 最新（Discourse 公开 RSS，无需 key）"""

    name = "linuxdo"
    layer = "zh"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None, store=None):
        cfg = config or {}
        self.paths: list[str] = cfg.get("paths", DEFAULT_PATHS)
        self.cooldown_hours = float(cfg.get("cooldown_hours", 3))
        self.store = store
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        left = cooldown_left(self.store, COOLDOWN_KEY)
        if left:
            raise SourceSkipped(f"{CF_SKIP}（还剩 {left / 3600:.1f}h）")
        cutoff = aware(since)
        seen: set[str] = set()
        items: list[RawItem] = []
        for path in self.paths:
            resp = self.client.get(f"{BASE}{path}", headers={"User-Agent": os.environ.get("FS_BROWSER_UA", UA),
                                                             "Accept": "application/rss+xml, application/xml"})
            if _is_challenge(resp):
                set_cooldown(self.store, COOLDOWN_KEY, self.cooldown_hours)
                if items:
                    break  # keep what the first feed gave us
                raise SourceSkipped(CF_SKIP)
            resp.raise_for_status()
            hot = "top" in path
            for it in self.parse(resp.text, hot=hot):
                if it.external_id in seen:
                    continue
                seen.add(it.external_id)
                if it.published_at >= cutoff or hot:  # daily-top keeps older topics that are hot today
                    items.append(it)
        return items

    def parse(self, xml: str, hot: bool = False) -> list[RawItem]:
        out: list[RawItem] = []
        root = ET.fromstring(xml.encode() if isinstance(xml, str) else xml)
        for rank, it in enumerate(root.iter("item"), 1):
            link = (it.findtext("link") or "").strip()
            m = _TID.search(link) or _TID.search(it.findtext("guid") or "")
            if not m:
                continue
            desc = it.findtext("description") or ""
            cnt = _COUNTS.search(desc)
            posts, people = (int(cnt.group(1)), int(cnt.group(2))) if cnt else (0, 0)
            try:
                ts = parsedate_to_datetime(it.findtext("pubDate") or "")
                ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                ts = datetime.now(timezone.utc)
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=m.group(1), url=link,
                title=(it.findtext("title") or "").strip()[:200],
                text=_strip(desc)[:MAX_TEXT],
                author=(it.findtext(f"{DC}creator") or "").strip() or None,
                published_at=ts,
                metrics={"posts_count": posts, "participants": people, "category": it.findtext("category") or "",
                         **({"daily_top_rank": rank} if hot else {})},
            ))
        return out
