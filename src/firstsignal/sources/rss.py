"""Generic RSS 2.0 / Atom feeds (works with RSSHub as an external service)."""

from __future__ import annotations

import hashlib
import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, register

ATOM = "{http://www.w3.org/2005/Atom}"
log = logging.getLogger(__name__)


def _parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        return aware(parsedate_to_datetime(s))
    except (TypeError, ValueError):
        pass
    try:
        return parse_iso(s)
    except ValueError:
        return None


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""


def parse_feed(xml: str | bytes) -> list[dict[str, Any]]:
    """Return entries as dicts: id, url, title, text, author, published."""
    root = ET.fromstring(xml)
    out: list[dict[str, Any]] = []
    for it in root.iter("item"):
        out.append({
            "id": _text(it.find("guid")) or _text(it.find("link")),
            "url": _text(it.find("link")),
            "title": _text(it.find("title")),
            "text": _text(it.find("description")),
            "author": _text(it.find("author")) or None,
            "published": _parse_date(_text(it.find("pubDate"))),
        })
    for e in root.iter(f"{ATOM}entry"):
        link = e.find(f"{ATOM}link[@rel='alternate']")
        if link is None:
            link = e.find(f"{ATOM}link")
        url = link.get("href", "") if link is not None else ""
        author = e.find(f"{ATOM}author/{ATOM}name")
        out.append({
            "id": _text(e.find(f"{ATOM}id")) or url,
            "url": url,
            "title": _text(e.find(f"{ATOM}title")),
            "text": _text(e.find(f"{ATOM}summary")) or _text(e.find(f"{ATOM}content")),
            "author": _text(author) or None,
            "published": _parse_date(_text(e.find(f"{ATOM}published")) or _text(e.find(f"{ATOM}updated"))),
        })
    return out


@register
class RSSSource(Source):
    name = "rss"
    layer = "discussion"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        # each feed: a URL string, or {url, layer?, max_items?} to override per feed
        self.feeds: list[str | dict[str, Any]] = cfg.get("feeds", [])
        self.layer = cfg.get("layer", self.layer)
        self.source_name: str = cfg.get("name", self.name)
        self.max_items: int | None = cfg.get("max_items")
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        cutoff = aware(since)
        items: list[RawItem] = []
        errors: list[str] = []
        for spec in self.feeds:
            f = spec if isinstance(spec, dict) else {"url": spec}
            feed, layer = f["url"], f.get("layer", self.layer)
            limit = f.get("max_items", self.max_items)
            try:
                resp = self.client.get(feed)
                resp.raise_for_status()
                entries = parse_feed(resp.content)
            except (httpx.HTTPError, ET.ParseError) as e:  # one dead feed must not sink the rest
                errors.append(f"{feed}: {type(e).__name__}")
                log.warning("rss feed %s failed: %s", feed, e)
                continue
            fresh = [e for e in entries if e["published"] is not None and e["published"] >= cutoff and e["url"]]
            for e in fresh[:limit] if limit else fresh:
                ext = e["id"] or hashlib.sha1(e["url"].encode()).hexdigest()
                items.append(RawItem(
                    source=self.source_name, layer=layer, external_id=ext,
                    url=e["url"], title=e["title"], text=e["text"], author=e["author"],
                    published_at=e["published"], metrics={"feed": feed},
                ))
        if errors and len(errors) == len(self.feeds):
            raise RuntimeError("all feeds failed: " + "; ".join(errors)[:180])
        return items
