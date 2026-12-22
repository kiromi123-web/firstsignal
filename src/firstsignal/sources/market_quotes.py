"""Price-move detection for the stocks board.

price_moves    : quotes for tickers the radar already saw (announcements in the last N hours) + an optional
                 watchlist, via Tencent's public quote endpoint (qt.gtimg.cn — US / HK / A-share, no key).
                 Emits one item per ticker per day when the move is abnormal, so "announcement + price
                 reaction" lands in the same event (entity clustering) and earns the multi-source bonus.
                 Unofficial public endpoint: low volume (≤ a few hundred tickers per hour), self-use.
polygon_movers : whole-US-market daily movers from Polygon.io grouped daily bars (free key, end-of-day).

Amounts carry their unit. Tencent's field 37 (成交额) is in 万元 for A-shares and in the trading currency for
Hong Kong and US quotes; until 2026-12-21 the text said 「成交额 452」 for 金科股份 (452 万元) and the judge wrote
「成交仅 270 元」 on the card. Text and metrics now state the amount in the currency's own unit (quote_text,
metrics amount / currency); upgrade() reads the items stored before that.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..storage import Store
from ._http import make_client
from .base import Source, SourceSkipped, register
from .markets_us import _us_eastern

CST = timezone(timedelta(hours=8))
CURRENCY = {"CN": "CNY", "HK": "HKD", "US": "USD"}  # what a market's prices and turnover are quoted in
CURRENCY_ZH = {"CNY": "元", "HKD": "港元", "USD": "美元"}
AMOUNT_SCALE = {"CN": 1e4}  # Tencent field 37: 万元 for A-shares, the currency's own unit for HK / US


def money(amount: float, currency: str) -> str:
    """「452 万元」 / 「5.448 亿港元」 / 「509 美元」: the unit is part of the number, so nobody reads 万元 as 元."""
    unit = CURRENCY_ZH.get(currency, currency)
    if amount >= 1e8:
        return f"{amount / 1e8:.4g} 亿{unit}"
    if amount >= 1e4:
        return f"{amount / 1e4:.4g} 万{unit}"
    return f"{amount:.0f} {unit}"


def quote_text(market: str, price: float, prev: float | None = None, amount: float | None = None,
               turnover: float | None = None, close: bool = False, approx: bool = False) -> str:
    """The text of a price item. `amount` in the currency's own unit (元 / 港元 / 美元), None when unknown; a
    turnover the endpoint does not provide (0 for every Hong Kong quote) is left out, not printed as 0.0%."""
    cur = CURRENCY.get(market, "USD")
    parts = [f"{'收盘' if close else '现价'} {price:g} {CURRENCY_ZH[cur]}"]
    if prev:
        parts.append(f"昨收 {prev:g} {CURRENCY_ZH[cur]}")
    if amount is not None:
        parts.append(f"成交额{'约' if close else ''} {money(amount, cur)}" if amount >= 1 else
                     ("成交额不足 1 万元" if approx else "成交额 0（尚无成交）"))
    if turnover:
        parts.append(f"换手 {turnover:g}%")
    return "，".join(parts)


_OLD_QUOTE = re.compile(r"现价 ([\d.]+)，昨收 ([\d.]+)，成交额 (\d+)，换手 ([\d.]+)%")
_OLD_BAR = re.compile(r"收盘 ([\d.]+)，成交额约 \$([\d.]+)M")


def upgrade(item: RawItem) -> RawItem:
    """A price item stored before 2026-12-21, with the text and metrics it would have now (a copy; any other item,
    and a text that is not in the old form, as it is). What the old text holds: price_moves 「现价 0.46，昨收 0.51，
    成交额 452，换手 1.23%」 — the amount is Tencent's field 37 rounded to a whole number: 万元 for an A-share (so
    known to the nearest 万元, and 「0」 means under half a 万元), 港元 / 美元 for the others; polygon_movers
    「收盘 2.29，成交额约 $492.7M」."""
    m = item.metrics or {}
    if item.source not in ("price_moves", "polygon_movers") or "change_pct" not in m:
        return item
    market = m.get("market") or "US"
    more: dict[str, Any] = {"currency": CURRENCY.get(market, "USD")}
    if item.source == "polygon_movers":
        if not (old := _OLD_BAR.fullmatch(item.text or "")):
            return item
        price, amount = float(old.group(1)), float(old.group(2)) * 1e6
        text = quote_text(market, price, amount=amount, close=True)
        more.update(price=price, amount=amount)
    else:
        if not (old := _OLD_QUOTE.fullmatch(item.text or "")):
            return item
        price, prev, turnover = float(old.group(1)), float(old.group(2)), float(old.group(4))
        amount = float(old.group(3)) * AMOUNT_SCALE.get(market, 1.0)
        text = quote_text(market, price, prev, amount, turnover, approx=market in AMOUNT_SCALE)
        more.update(amount=amount, name=item.title.split("（")[0])
        if turnover:
            more["turnover_pct"] = turnover
    return item.model_copy(update={"text": text, "metrics": {**m, **more}})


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
            # amount: field 37 in the currency's own unit (元 / 港元 / 美元) — it comes in 万元 for A-shares
            q = {"name": f[1], "price": num(3), "prev": num(4), "pct": num(32), "time": _quote_time(market, f[30]),
                 "amount": num(37) * AMOUNT_SCALE.get(market, 1.0), "turnover": num(38), "mcap_yi": num(44),
                 "market": market}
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
                text=quote_text(market, q["price"], q["prev"], q["amount"], q["turnover"]),
                published_at=min(now, q["time"]),
                metrics={"entity": ent, "ticker": ticker, "market": market, "change_pct": pct, "price": q["price"],
                         "category_hint": "股价异动", "heat": min(15.0, abs(pct)), "name": q["name"],
                         "amount": q["amount"], "currency": CURRENCY[market],
                         **({"turnover_pct": q["turnover"]} if q["turnover"] else {})},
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
                text=quote_text("US", r["c"], amount=r["c"] * r.get("v", 0), close=True),
                published_at=min(now, d1.replace(hour=21, minute=0, second=0, microsecond=0)),
                metrics={"entity": f"US:{r['T']}", "ticker": r["T"], "market": "US", "change_pct": round(pct, 2),
                         "category_hint": "股价异动", "heat": min(15.0, abs(pct) / 3), "price": r["c"],
                         "amount": round(r["c"] * r.get("v", 0), 2), "currency": "USD"},
            ))
        return out
