"""Polymarket prediction markets — public read-only Gamma API, no key, no trading.

Two kinds of items:
  new   : an event (a question people can bet on) opened since `since`, with real liquidity behind it
  move  : a market whose implied probability moved sharply in the last 24h on real volume

A prediction market tells you what bettors expect, not what happened: items are evidence / triggers,
never facts. Routing by Polymarket's own tags (they are only a fetch filter, not boards of ours):
  crypto tag                    → crypto board
  only AI / tech tags           → tech board (kept only when it joins an existing topic, see pipeline)
  business / economy / finance  → stocks board
Price-target markets ("above $165 by…", "dip to $0.60") and recurring up/down markets are skipped:
they are bets on a price, which the stocks and crypto boards must not relay as a forecast.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, register

API = "https://gamma-api.polymarket.com"
DEFAULT_TAGS = ["ai", "tech", "business", "economy", "finance", "crypto"]
NOISE_TAGS = {"recurring", "up or down", "hide from new", "hit price", "crypto prices", "stock prices"}
PRICE_RE = re.compile(
    r"(?:above|below|over|under|hit|hits|reach|reaches|dip to|drop to|fall to|close (?:above|below|at)|"
    r"trade (?:above|below))\s+\$?\d|(?:above|below|over|under)\b[^?]{0,40}\$\s?\d|what price will|price of .+ (?:on|by|in) |all[- ]time high|market cap|"
    r"largest company|fear & greed", re.I)

# Well-known listed companies → entity used by the stocks board to group items about one company.
COMPANIES = {
    "nvidia": "NVDA", "tesla": "TSLA", "apple": "AAPL", "microsoft": "MSFT", "meta": "META", "alphabet": "GOOGL",
    "google": "GOOGL", "amazon": "AMZN", "netflix": "NFLX", "gamestop": "GME", "ebay": "EBAY", "paypal": "PYPL",
    "starbucks": "SBUX", "chipotle": "CMG", "merck": "MRK", "moderna": "MRNA", "t-mobile": "TMUS", "intel": "INTC",
    "amd": "AMD", "palantir": "PLTR", "coinbase": "COIN", "microstrategy": "MSTR", "boeing": "BA", "disney": "DIS",
    "pinterest": "PINS", "oracle": "ORCL", "salesforce": "CRM", "uber": "UBER", "robinhood": "HOOD",
    "broadcom": "AVGO", "micron": "MU", "jpmorgan": "JPM", "walmart": "WMT", "pfizer": "PFE", "reddit": "RDDT",
    "snowflake": "SNOW", "adobe": "ADBE", "spotify": "SPOT", "airbnb": "ABNB", "paramount": "PARA",
    "warner bros": "WBD", "ford": "F", "general motors": "GM", "exxon": "XOM", "goldman sachs": "GS",
}
COINS = {"bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH", "eth": "ETH", "solana": "SOL", "xrp": "XRP",
         "ripple": "XRP", "dogecoin": "DOGE", "cardano": "ADA", "bnb": "BNB", "tether": "USDT", "usdc": "USDC",
         "hyperliquid": "HYPE", "chainlink": "LINK", "sui": "SUI", "tron": "TRX"}
_COMPANY_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(sorted(map(re.escape, COMPANIES), key=len, reverse=True))
                         + r")(?![a-z0-9])", re.I)
_COIN_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(sorted(map(re.escape, COINS), key=len, reverse=True))
                      + r")(?![a-z0-9])", re.I)

STOCK_HINTS = [
    ("宏观政策", re.compile(r"\bfed\b|fomc|interest rate|rate (?:cut|hike)|treasury|yield|inflation|\bcpi\b|recession|"
                        r"central bank|bank of |tariff|\bgdp\b|unemployment|budget", re.I)),
    ("并购重组", re.compile(r"acqui|merger|merge with|takeover|take over|majority control|buyout", re.I)),
    ("破产重整", re.compile(r"default|bankrupt|chapter 11", re.I)),
    ("高管变动", re.compile(r"\bceo\b|resign|step down|out as|fired|ousted", re.I)),
    ("IPO", re.compile(r"\bipo\b|go public|public listing|direct listing", re.I)),
    ("业绩财报", re.compile(r"earnings|revenue|quarterly|guidance", re.I)),
    ("监管处罚", re.compile(r"\bsec\b|antitrust|lawsuit|fine[sd]?\b|indict|charged|ban(?:ned)?\b", re.I)),
]
CRYPTO_HINTS = [
    ("安全事件", re.compile(r"hack|exploit|drain|stolen", re.I)),
    ("监管", re.compile(r"\bsec\b|\bcftc\b|\betf\b|regulat|lawsuit|ban(?:ned)?\b|approve|legal tender|reserve", re.I)),
    ("上币", re.compile(r"launch a token|token launch|airdrop|\blist(?:ed|ing)?\b|\btge\b", re.I)),
]


def _f(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _labels(ev: dict) -> set[str]:
    return {str(t.get("label") or "").strip().lower() for t in ev.get("tags") or []}


def _yes_price(m: dict) -> float | None:
    try:
        p = json.loads(m.get("outcomePrices") or "[]")
        return float(p[0]) if p else None
    except (ValueError, TypeError):
        return None


def board_and_entity(title: str, labels: set[str]) -> tuple[str, str]:
    """(board, entity) for a market. An entity is set only when the text names exactly one known company / coin."""
    crypto = bool(labels & {"crypto", "bitcoin", "ethereum", "token launch", "pre-market", "stablecoins"})
    companies = {COMPANIES[m.lower()] for m in _COMPANY_RE.findall(title)}
    if crypto:
        coins = {COINS[m.lower()] for m in _COIN_RE.findall(title)}
        return "crypto", (f"COIN:{next(iter(coins))}" if len(coins) == 1 else "")
    ent = f"US:{next(iter(companies))}" if len(companies) == 1 else ""
    if labels & {"business", "economy", "finance", "stocks", "ipos", "earnings", "fed", "fed rates", "macro indicators"}:
        return "stocks", ent
    if labels & {"ai", "tech", "big tech"}:
        return "tech", ""
    return "stocks", ent


def category_hint(board: str, text: str) -> str:
    for label, rx in (CRYPTO_HINTS if board == "crypto" else STOCK_HINTS if board == "stocks" else []):
        if rx.search(text):
            return label
    return "行业新闻" if board == "crypto" else ""


def heat(volume_24h: float, delta: float = 0.0) -> float:
    """0–15: money actually traded in 24h ($1k → 0, $10k → 3, $1M → 9) plus the size of the probability move."""
    vol = 3.0 * math.log10(max(volume_24h, 1000.0) / 1000.0)
    return round(min(15.0, vol + 20.0 * abs(delta)), 1)


@register
class PolymarketSource(Source):
    """Polymarket 预测市场：新开盘的问题 + 概率一天内大幅变动的市场（公开只读接口，无需密钥）"""

    name = "polymarket"
    layer = "hype"
    board = "stocks"  # per-item board is set in metrics; this is only the fallback

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.tags: list[str] = [str(t) for t in cfg.get("tags", DEFAULT_TAGS)]
        self.min_liquidity = float(cfg.get("min_liquidity", 1000))      # new events: dollars resting in the book
        self.min_move = float(cfg.get("min_move", 0.08))                # probability points (0.08 = 8 points)
        self.min_move_volume = float(cfg.get("min_move_volume", 3000))  # that market's 24h volume in dollars
        self.big_volume = float(cfg.get("big_volume", 100000))          # on this much volume a smaller move counts
        self.big_move = float(cfg.get("big_move", 0.04))
        self.limit = int(cfg.get("limit", 100))
        self.skip_tags = {str(t).lower() for t in cfg.get("skip_tags", NOISE_TAGS)}
        self.client = make_client(client)

    def _get(self, path: str, **params: Any) -> Any:
        resp = self.client.get(f"{API}{path}", params=params)
        resp.raise_for_status()
        return resp.json()

    def _events(self) -> list[dict]:
        seen: dict[str, dict] = {}
        errors: list[str] = []
        for slug in self.tags:
            try:
                tag_id = self._get(f"/tags/slug/{slug}")["id"]
                for order in ("startDate", "volume24hr"):
                    for ev in self._get("/events", limit=self.limit, active="true", closed="false", tag_id=tag_id,
                                        order=order, ascending="false"):
                        seen.setdefault(str(ev.get("id")), ev)
            except Exception as e:  # one tag failing must not hide the others
                errors.append(f"{slug}: {type(e).__name__}")
        if errors and len(errors) == len(self.tags):
            raise RuntimeError("; ".join(errors))
        return list(seen.values())

    def _is_move(self, delta: float, volume: float) -> bool:
        return (abs(delta) >= self.min_move and volume >= self.min_move_volume) or \
               (abs(delta) >= self.big_move and volume >= self.big_volume)

    def _describe(self, ev: dict, focus: dict | None = None) -> str:
        """Plain facts for the judge: what the question is and what the odds / money look like."""
        markets = [m for m in ev.get("markets") or [] if not m.get("closed") and _yes_price(m) is not None]
        markets.sort(key=lambda m: -_f(m.get("volume24hr")))
        if focus is not None:
            markets = [focus] + [m for m in markets if m is not focus]
        lines = ["Polymarket 预测市场（押注概率只代表下注者的看法，不是事实）。"]
        for m in markets[:4]:
            p, d = _yes_price(m), m.get("oneDayPriceChange")
            chg = f"，24 小时变化 {_f(d) * 100:+.0f} 个点" if d is not None else ""
            lines.append(f"- {m.get('question') or ev.get('title')}：押「是」的概率 {p * 100:.0f}%{chg}"
                         f"，24 小时成交 ${_f(m.get('volume24hr')):,.0f}")
        lines.append(f"整个问题：24 小时成交 ${_f(ev.get('volume24hr')):,.0f}，累计成交 ${_f(ev.get('volume')):,.0f}，"
                     f"挂单资金 ${_f(ev.get('liquidity')):,.0f}，开盘 {str(ev.get('startDate') or '')[:10]}，"
                     f"到期 {str(ev.get('endDate') or '')[:10]}")
        desc = re.sub(r"\s+", " ", str(ev.get("description") or "")).strip()
        if desc:
            lines.append("判定规则：" + desc[:300])
        return "\n".join(lines)

    def _item(self, ev: dict, kind: str, title: str, published: datetime, focus: dict | None, delta: float,
              volume: float, ext: str) -> RawItem:
        labels = _labels(ev)
        board, entity = board_and_entity(f"{ev.get('title') or ''} {title}", labels)
        metrics: dict[str, Any] = {
            "board": board, "kind": kind, "heat": heat(volume, delta), "volume_24h": round(volume),
            "liquidity": round(_f(ev.get("liquidity"))), "tags": sorted(labels)[:8],
        }
        if entity:
            metrics["entity"] = entity
        hint = category_hint(board, f"{ev.get('title') or ''} {title}")
        if hint:
            metrics["category_hint"] = hint
        if focus is not None:
            metrics["probability"] = _yes_price(focus)
            metrics["change_1d"] = round(delta, 3)
        return RawItem(source=self.name, layer=self.layer, external_id=ext,
                       url=f"https://polymarket.com/event/{ev.get('slug')}", title=title,
                       text=self._describe(ev, focus), published_at=published, metrics=metrics)

    def fetch(self, since: datetime) -> list[RawItem]:
        cutoff, now, out = aware(since), datetime.now(timezone.utc), []
        for ev in self._events():
            title = str(ev.get("title") or "").strip()
            if not title or _labels(ev) & self.skip_tags or PRICE_RE.search(title):
                continue
            try:
                started = parse_iso(str(ev.get("startDate")))
            except (ValueError, TypeError):
                started = None
            if started and started >= cutoff and _f(ev.get("liquidity")) >= self.min_liquidity:
                out.append(self._item(ev, "new", f"Polymarket new market: {title}", started, None, 0.0,
                                      _f(ev.get("volume24hr")), f"new:{ev.get('id')}"))
            best: tuple[float, dict, float] | None = None
            for m in ev.get("markets") or []:
                d = m.get("oneDayPriceChange")
                q = str(m.get("question") or "")
                if d is None or m.get("closed") or _yes_price(m) is None or PRICE_RE.search(q):
                    continue
                delta, vol = _f(d), _f(m.get("volume24hr"))
                if self._is_move(delta, vol) and (best is None or abs(delta) > abs(best[0])):
                    best = (delta, m, vol)
            if best:
                delta, m, vol = best
                p1 = _yes_price(m) or 0.0
                p0 = min(1.0, max(0.0, p1 - delta))
                q = str(m.get("question") or title).strip()
                # one item per event per day: the same swing is not re-reported every hour
                out.append(self._item(ev, "move", f"Polymarket odds moved: {q} — {p0 * 100:.0f}% → {p1 * 100:.0f}% in 24h",
                                      now, m, delta, vol, f"move:{ev.get('id')}:{now:%Y%m%d}"))
        return out
