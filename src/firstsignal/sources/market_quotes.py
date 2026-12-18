"""Price-move detection for the stocks board.

price_moves    : quotes for tickers the radar already saw (announcements in the last N hours) + an optional
                 watchlist, via Tencent's public quote endpoint (qt.gtimg.cn — US / HK / A-share, no key).
                 Emits one item per ticker per day when the move is abnormal, so "announcement + price
                 reaction" lands in the same event (entity clustering) and earns the multi-source bonus.
                 Unofficial public endpoint: low volume (≤ a few hundred tickers per hour), self-use.
polygon_movers : whole-US-market daily movers from Polygon.io grouped daily bars (free key, end-of-day).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..storage import Store
from ._http import make_client
from .base import Source, SourceSkipped, register
from .markets_us import _us_eastern

CST = timezone(timedelta(hours=8))


def tencent_code(entity: str) -> str | None:
    market, _, code = entity.partition(":")
    if market == "US" and code and not code.startswith("CIK"):
        return "us" + code.replace("-", ".")
    if market == "HK" and code.isdigit():
        return "hk" + code.zfill(5)
    if market == "CN" and code.isdigit() and len(code) == 6:
        return ("sh" if code[0] in "569" else "bj" if code[0] in "48" else "sz") + code
    return None


def _quote_time(market: str, s: str) -> datetime | None:
    try:
        if market == "US":
            d = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
            return _us_eastern(d.strftime("%m/%d/%Y"), d.strftime("%H:%M:%S"))
        if market == "HK":
            return datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=CST)
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=CST)
    except ValueError:
        return None


def parse_quotes(text: str) -> dict[str, dict[str, Any]]:
    """'v_sh601969="1~海南矿业~601969~7.34~7.28~…";' → {code: {...}} (fields per Tencent's quote layout)."""
    out: dict[str, dict[str, Any]] = {}
    for line in text.split(";"):
        key, _, val = line.strip().partition("=")
        f = val.strip().strip('"').split("~")
        if not key.startswith("v_") or len(f) < 50:
            continue
        code = key[2:]
        market = "US" if code.startswith("us") else "HK" if code.startswith("hk") else "CN"
        num = lambda i: float(f[i]) if f[i] not in ("", "-") else 0.0  # noqa: E731
        try:
            q = {"name": f[1], "price": num(3), "prev": num(4), "pct": num(32), "time": _quote_time(market, f[30]),
                 "amount": num(37), "turnover": num(38), "mcap_yi": num(44), "market": market}
        except (ValueError, IndexError):
            continue
        if market == "CN":
            q.update(limit_up=num(47), limit_down=num(48), vol_ratio=num(49))
        if q["price"] > 0 and q["prev"] > 0 and q["time"]:
            out[code] = q
    return out


@register
class PriceMovesSource(Source):
    """股价异动：对雷达近期出现过的美股/港股/A 股标的查行情（腾讯公开行情接口）"""

    name = "price_moves"
    layer = "fact"
    board = "stocks"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None):
        cfg = config or {}
        self.lookback_h: float = float(cfg.get("lookback_hours", 72))
        self.watchlist: list[str] = cfg.get("watchlist", [])  # extra entities, e.g. ["US:NVDA", "HK:00700"]
        self.min_pct = {"US": 8.0, "HK": 8.0, "CN": 7.0} | cfg.get("min_pct", {})
        self.max_tickers: int = int(cfg.get("max_tickers", 600))
        self.store = store
        self.client = make_client(client)

    def universe(self, now: datetime) -> list[str]:
        ents: dict[str, None] = dict.fromkeys(self.watchlist)
        if self.store is not None:
            since = (now - timedelta(hours=self.lookback_h)).isoformat()
            for (m,) in self.store.conn.execute(
                    "SELECT metrics FROM raw_items WHERE published_at >= ? AND source != ? ORDER BY published_at DESC",
                    (since, self.name)):
                e = (json.loads(m or "{}") or {}).get("entity") or ""
                if e[:3] in ("US:", "HK:", "CN:"):
                    ents.setdefault(e)
        return list(ents)[: self.max_tickers]

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        codes = {c: e for e in self.universe(now) if (c := tencent_code(e))}
        if not codes:
            return []
        quotes: dict[str, dict[str, Any]] = {}
        keys = list(codes)
        for i in range(0, len(keys), 60):
            resp = self.client.get("https://qt.gtimg.cn/q=" + ",".join(keys[i:i + 60]))
            resp.raise_for_status()
            quotes.update(parse_quotes(resp.content.decode("gbk", "ignore")))
        out: list[RawItem] = []
        for code, q in quotes.items():
            ent = codes.get(code)
            if not ent or (now - q["time"]).total_seconds() > 36 * 3600:
                continue  # suspended / stale quote
            pct, market = q["pct"], q["market"]
            tags = []
            if market == "CN" and q.get("limit_up") and q["price"] >= q["limit_up"] - 1e-6:
                tags.append("涨停")
            if market == "CN" and q.get("limit_down") and q["price"] <= q["limit_down"] + 1e-6:
                tags.append("跌停")
            if market == "CN" and q.get("vol_ratio", 0) >= 3 and abs(pct) >= 4:
                tags.append(f"量比 {q['vol_ratio']:.1f}")
            if abs(pct) < self.min_pct[market] and not tags:
                continue
            day = q["time"].astimezone(CST if market != "US" else timezone(timedelta(hours=-5)))
            ticker = ent.split(":", 1)[1]
            suffix = {"US": "", "HK": ".HK", "CN": ""}[market]
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=f"{code}:{day:%Y%m%d}",
                url=f"https://gu.qq.com/{code}",
                title=f"{q['name']}（{ticker}{suffix}）股价异动 {pct:+.2f}%" + (f"（{'，'.join(tags)}）" if tags else ""),
                text=f"现价 {q['price']}，昨收 {q['prev']}，成交额 {q['amount']:.0f}，换手 {q['turnover']}%",
                published_at=min(now, q["time"]),
                metrics={"entity": ent, "ticker": ticker, "market": market, "change_pct": pct, "price": q["price"],
                         "category_hint": "股价异动", "heat": min(15.0, abs(pct))},
            ))
        return out


@register
class PolygonMoversSource(Source):
    """美股全市场日线异动（Polygon.io 免费 key，收盘后数据）"""

    name = "polygon_movers"
    layer = "fact"
    board = "stocks"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 api_key: str | None = None):
        cfg = config or {}
        self.api_key = api_key if api_key is not None else os.environ.get("POLYGON_API_KEY", "")
        self.min_pct: float = float(cfg.get("min_pct", 20))
        self.min_dollar_vol: float = float(cfg.get("min_dollar_volume", 5_000_000))
        self.min_price: float = float(cfg.get("min_price", 1.0))
        self.top: int = int(cfg.get("top", 25))
        self.client = make_client(client, timeout=60.0)

    def _grouped(self, day: datetime) -> list[dict]:
        resp = self.client.get(f"https://api.polygon.io/v2/aggs/grouped/locale/us/market/stocks/{day:%Y-%m-%d}",
                               params={"adjusted": "true", "apiKey": self.api_key})
        resp.raise_for_status()
        return resp.json().get("results") or []

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.api_key:
            raise SourceSkipped("polygon_movers: POLYGON_API_KEY not set")
        now = datetime.now(timezone.utc)
        days, d = [], now - timedelta(days=1)
        while len(days) < 2:  # last two weekdays with data (free tier = end-of-day)
            if d.weekday() < 5:
                rows = self._grouped(d)
                if rows:
                    days.append((d, rows))
            d -= timedelta(days=1)
            if (now - d).days > 10:
                return []
        (d1, today), (_, prev) = days
        prev_close = {r["T"]: r["c"] for r in prev}
        moves = []
        for r in today:
            p0 = prev_close.get(r["T"])
            if not p0 or r["c"] < self.min_price or r["c"] * r.get("v", 0) < self.min_dollar_vol:
                continue
            pct = (r["c"] / p0 - 1) * 100
            if abs(pct) >= self.min_pct:
                moves.append((abs(pct), pct, r))
        out = []
        for _, pct, r in sorted(moves, key=lambda x: x[0], reverse=True)[: self.top]:
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=f"{r['T']}:{d1:%Y%m%d}",
                url=f"https://finance.yahoo.com/quote/{r['T']}", title=f"{r['T']} 日线异动 {pct:+.1f}%（{d1:%m-%d} 收盘）",
                text=f"收盘 {r['c']}，成交额约 ${r['c'] * r.get('v', 0) / 1e6:.1f}M",
                published_at=min(now, d1.replace(hour=21, minute=0, second=0, microsecond=0)),
                metrics={"entity": f"US:{r['T']}", "ticker": r["T"], "market": "US", "change_pct": round(pct, 2),
                         "category_hint": "股价异动", "heat": min(15.0, abs(pct) / 3)},
            ))
        return out
