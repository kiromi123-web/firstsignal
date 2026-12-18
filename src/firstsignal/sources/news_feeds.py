"""Per-board news feeds (thin RSS subclasses so each has its own name, board and default feeds)."""

from __future__ import annotations

from typing import Any

import httpx

from .base import register
from .rss import RSSSource


@register
class MarketNewsSource(RSSSource):
    """股票板块官方新闻：美联储、SEC、港交所新闻稿"""

    name = "market_news"
    layer = "fact"
    board = "stocks"
    DEFAULT_FEEDS = [
        "https://www.federalreserve.gov/feeds/press_all.xml",
        "https://www.sec.gov/news/pressreleases.rss",
        "https://www.hkex.com.hk/Services/RSS-Feeds/News-Releases?sc_lang=en",
    ]

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = dict(config or {})
        cfg.setdefault("feeds", self.DEFAULT_FEEDS)
        cfg.setdefault("layer", self.layer)
        cfg["name"] = self.name
        super().__init__(cfg, client)


@register
class CryptoNewsSource(RSSSource):
    """加密货币新闻：CoinDesk、The Block"""

    name = "crypto_news"
    layer = "discussion"
    board = "crypto"
    DEFAULT_FEEDS = [
        "https://www.coindesk.com/arc/outboundfeeds/rss/",
        "https://www.theblock.co/rss.xml",
    ]

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = dict(config or {})
        cfg.setdefault("feeds", self.DEFAULT_FEEDS)
        cfg.setdefault("layer", self.layer)
        cfg["name"] = self.name
        super().__init__(cfg, client)
