"""Crypto board sources — official public APIs only, no keys.

exchange_listings : new base assets on Coinbase / OKX / Upbit (diff of the public instrument lists)
binance_ann       : Binance announcement CMS (new listings / delistings)
coingecko_trending: CoinGecko trending searches
defillama         : DeFi hacks + large TVL moves
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..snapshots import PageSnapshots
from ..storage import Store
from ._http import aware, from_epoch, make_client
from .base import Source, register

EXCHANGES = {
    # name → (url, extractor → set of base assets, heat)
    "upbit": ("https://api.upbit.com/v1/market/all",
              lambda d: {m["market"].split("-", 1)[1] for m in d if m["market"].startswith("KRW-")}, 15),
    "coinbase": ("https://api.exchange.coinbase.com/products",
                 lambda d: {p["base_currency"] for p in d if p.get("status") == "online"}, 12),
    "okx": ("https://www.okx.com/api/v5/public/instruments?instType=SPOT",
            lambda d: {i["baseCcy"] for i in d.get("data", []) if i.get("state") in ("live", "preopen")}, 10),
}
EX_ZH = {"upbit": "Upbit（韩元市场）", "coinbase": "Coinbase", "okx": "OKX"}


@register
class ExchangeListingsSource(Source):
    """交易所新上币监控：Coinbase / OKX / Upbit 公开交易对列表对比"""

    name = "exchange_listings"
    layer = "fact"
    board = "crypto"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None):
        cfg = config or {}
        self.exchanges: list[str] = [e for e in cfg.get("exchanges", list(EXCHANGES)) if e in EXCHANGES]
        self.client = make_client(client)
        self.snapshots = PageSnapshots(store or Store(cfg.get("db_path", ":memory:")))

    def fetch(self, since: datetime) -> list[RawItem]:
        now, out, errors = datetime.now(timezone.utc), [], []
        for ex in self.exchanges:
            url, extract, heat = EXCHANGES[ex]
            try:
                resp = self.client.get(url)
                resp.raise_for_status()
                current = extract(resp.json())
            except Exception as e:  # one exchange down must not hide the others
                errors.append(f"{ex}: {type(e).__name__}")
                continue
            if len(current) < 20:  # partial/empty response → never treat as "everything delisted"
                errors.append(f"{ex}: suspicious list size {len(current)}")
                continue
            key = f"listings:{ex}"
            prev = self.snapshots.latest(key)
            self.snapshots.save(key, "\n".join(sorted(current)), now)
            if prev is None:
                continue  # first sighting = baseline
            for base in sorted(current - set(prev[1].splitlines())):
                out.append(RawItem(
                    source=self.name, layer=self.layer, external_id=f"{ex}:{base}", url=url,
                    title=f"{EX_ZH[ex]} 新上线 {base}", text=f"{ex} 公开交易对列表新增基础资产 {base}",
                    published_at=now,
                    metrics={"entity": f"COIN:{base.upper()}", "symbol": base.upper(), "exchange": ex,
                             "category_hint": "上币", "heat": heat},
                ))
        if errors and len(errors) == len(self.exchanges):
            raise RuntimeError("; ".join(errors))
        return out


BINANCE_CATALOGS = {48: "上币", 161: "下架", 49: "交易所动态", 93: "活动"}
SYMBOL_RE = re.compile(r"\(([A-Z0-9]{2,12})\)")


@register
class BinanceAnnouncementsSource(Source):
    """币安公告：新币上线 / 下架"""

    name = "binance_ann"
    layer = "fact"
    board = "crypto"
    URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.catalogs: list[int] = [int(c) for c in cfg.get("catalogs", [48, 161])]
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        cutoff, out = aware(since), []
        for cat in self.catalogs:
            resp = self.client.get(self.URL, params={"type": 1, "catalogId": cat, "pageNo": 1, "pageSize": 20})
            resp.raise_for_status()
            for c in (resp.json().get("data") or {}).get("catalogs") or []:
                for a in c.get("articles") or []:
                    ts = from_epoch(a["releaseDate"] / 1000)
                    if ts < cutoff:
                        continue
                    syms = SYMBOL_RE.findall(a["title"])
                    label = BINANCE_CATALOGS.get(cat, "交易所动态")
                    out.append(RawItem(
                        source=self.name, layer=self.layer, external_id=str(a["id"]),
                        url=f"https://www.binance.com/en/support/announcement/detail/{a['code']}",
                        title=a["title"], published_at=ts,
                        metrics={"entity": f"COIN:{syms[0]}" if syms else "", "symbols": syms, "exchange": "binance",
                                 "category_hint": label, "heat": 14 if cat == 48 else 8},
                    ))
        return out


@register
class CoinGeckoTrendingSource(Source):
    """CoinGecko 热搜币种（排除市值前 N 的大币）"""

    name = "coingecko_trending"
    layer = "hype"
    board = "crypto"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.min_rank: int = int(cfg.get("min_mcap_rank", 11))  # skip BTC/ETH/… they are always "trending"
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        resp = self.client.get("https://api.coingecko.com/api/v3/search/trending")
        resp.raise_for_status()
        now, out = datetime.now(timezone.utc), []
        for pos, c in enumerate(resp.json().get("coins") or [], 1):
            it = c.get("item") or {}
            rank = it.get("market_cap_rank")
            if rank is not None and rank < self.min_rank:
                continue
            chg = ((it.get("data") or {}).get("price_change_percentage_24h") or {}).get("usd")
            sym = (it.get("symbol") or "").upper()
            heat = max(0.0, 12 - pos) + (4 if chg is not None and abs(chg) >= 20 else 0)
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=f"{it.get('id')}:{now:%Y%m%d}",
                url=f"https://www.coingecko.com/en/coins/{it.get('id')}",
                title=f"CoinGecko 热搜第 {pos}：{it.get('name')}（{sym}）"
                      + (f" 24h {chg:+.1f}%" if chg is not None else ""),
                text=f"市值排名 {rank}" if rank else "市值排名未知", published_at=now,
                metrics={"entity": f"COIN:{sym}", "symbol": sym, "trend_pos": pos, "mcap_rank": rank,
                         "change_24h": chg, "category_hint": "热度异动", "heat": heat},
            ))
        return out


@register
class DefiLlamaSource(Source):
    """DeFiLlama：链上安全事件（被盗/攻击）+ 大额 TVL 异动"""

    name = "defillama"
    layer = "fact"
    board = "crypto"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.min_hack_usd: float = float(cfg.get("min_hack_usd", 100_000))
        self.min_tvl: float = float(cfg.get("min_tvl", 20_000_000))
        self.min_tvl_change: float = float(cfg.get("min_tvl_change_pct", 25))
        self.client = make_client(client, timeout=45.0)

    def fetch(self, since: datetime) -> list[RawItem]:
        cutoff, now, out = aware(since), datetime.now(timezone.utc), []
        resp = self.client.get("https://api.llama.fi/hacks")
        resp.raise_for_status()
        for h in resp.json():
            ts = from_epoch(h["date"])
            amt = float(h.get("amount") or 0)
            if ts < cutoff - timedelta(days=1) or amt < self.min_hack_usd:  # hacks are dated by day
                continue
            chains = "、".join(h.get("chain") or [])
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=f"hack:{h['name']}:{h['date']}",
                url="https://defillama.com/hacks",
                title=f"安全事件：{h['name']} 被攻击，损失约 ${amt / 1e6:.2f}M（{chains}）",
                text=h.get("description") or f"{h.get('classification')} / {h.get('technique')}",
                published_at=max(ts, now - timedelta(hours=6)),
                metrics={"entity": f"DEFI:{h['name']}", "amount_usd": amt, "category_hint": "安全事件",
                         "heat": min(15.0, 3 * math.log10(max(amt, 1) / 1e4))},
            ))
        resp = self.client.get("https://api.llama.fi/protocols")
        resp.raise_for_status()
        for p in resp.json():
            tvl, chg = p.get("tvl") or 0, p.get("change_1d")
            if p.get("category") == "CEX" or tvl < self.min_tvl or chg is None or abs(chg) < self.min_tvl_change:
                continue
            sym = p.get("symbol") if p.get("symbol") not in (None, "-") else None
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=f"tvl:{p['slug']}:{now:%Y%m%d}",
                url=f"https://defillama.com/protocol/{p['slug']}",
                title=f"TVL 异动：{p['name']} 24h {chg:+.0f}%（TVL ${tvl / 1e6:.0f}M，{p.get('category')}）",
                text=f"链：{'、'.join((p.get('chains') or [])[:5])}", published_at=now,
                metrics={"entity": f"COIN:{sym.upper()}" if sym else f"DEFI:{p['name']}", "tvl": tvl,
                         "change_1d": chg, "category_hint": "资金异动", "heat": min(15.0, abs(chg) / 5)},
            ))
        return out
