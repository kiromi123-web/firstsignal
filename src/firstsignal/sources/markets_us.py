"""US equities: SEC EDGAR current filings + Nasdaq trading halts (both official, free, no key)."""

from __future__ import annotations

import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client
from .base import Source, register
from .rss import parse_feed

# SEC fair-access policy: automated clients must declare "<org> <contact email>" in the User-Agent.
# Set FS_SEC_USER_AGENT to your own contact; the example.com fallback only keeps the source working.
SEC_UA = os.environ.get("FS_SEC_USER_AGENT", "FirstSignal research firstsignal@example.com")

# 8-K item → (category, weight hint). Category labels are shared with lenses/stocks.yaml.
ITEM_CATEGORY = {
    "1.01": "重大合同", "1.02": "重大合同", "1.03": "破产重整", "1.05": "安全事件",
    "2.01": "并购重组", "2.02": "业绩财报", "2.05": "重组裁员", "2.06": "资产减值",
    "3.01": "退市风险", "3.03": "股东权益变更", "4.01": "审计变更", "4.02": "财报重述",
    "5.01": "控制权变更", "5.02": "高管变动", "5.03": "章程变更", "7.01": "其他披露", "8.01": "其他披露",
}
ROUTINE_ITEMS = {"9.01", "5.07", "5.03", "3.02", "7.01"}  # exhibits, vote results, bylaws, unregistered sales, Reg FD
_TICKERS: dict[str, Any] = {"ts": 0.0, "map": {}}


def _ticker_map(client: httpx.Client) -> dict[int, tuple[str, str]]:
    """CIK → (ticker, title), cached for a day. Listed companies only."""
    if time.time() - _TICKERS["ts"] < 86400 and _TICKERS["map"]:
        return _TICKERS["map"]
    resp = client.get("https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": SEC_UA})
    resp.raise_for_status()
    m: dict[int, tuple[str, str]] = {}
    for row in resp.json().values():
        m.setdefault(int(row["cik_str"]), (row["ticker"], row["title"]))  # first = primary share class
    _TICKERS.update(ts=time.time(), map=m)
    return m


@register
class SECEdgarSource(Source):
    """SEC EDGAR 最新 8-K 等公告（美股一手披露）"""

    name = "sec_edgar"
    layer = "fact"
    board = "stocks"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.forms: list[str] = cfg.get("forms", ["8-K"])
        self.count: int = int(cfg.get("count", 100))
        self.require_ticker: bool = bool(cfg.get("require_ticker", True))
        self.skip_routine: bool = bool(cfg.get("skip_routine", True))
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        cutoff = aware(since)
        tickers = _ticker_map(self.client) if self.require_ticker else {}
        out: list[RawItem] = []
        for form in self.forms:
            resp = self.client.get("https://www.sec.gov/cgi-bin/browse-edgar", headers={"User-Agent": SEC_UA},
                                   params={"action": "getcurrent", "type": form, "count": self.count,
                                           "output": "atom"})
            resp.raise_for_status()
            for e in parse_feed(resp.content):
                if not e["published"] or e["published"] < cutoff:
                    continue
                m = re.match(r"^(\S+) - (.+?) \((\d{10})\)", e["title"])
                if not m:
                    continue
                f, company, cik = m.group(1), m.group(2), int(m.group(3))
                if f != form:  # getcurrent also lists amendments / related forms
                    continue
                tk = tickers.get(cik)
                if self.require_ticker and not tk:
                    continue  # ABS trusts, funds, private filers
                items = re.findall(r"Item (\d+\.\d+):\s*([^<\n]+)", e["text"] or "")
                codes = [c for c, _ in items]
                if self.skip_routine and codes and all(c in ROUTINE_ITEMS for c in codes):
                    continue
                cats = [ITEM_CATEGORY[c] for c in codes if c in ITEM_CATEGORY and c not in ROUTINE_ITEMS]
                ticker = tk[0] if tk else f"CIK{cik}"
                desc = "; ".join(f"Item {c} {t.strip()}" for c, t in items if c != "9.01")
                out.append(RawItem(
                    source=self.name, layer=self.layer, external_id=e["id"] or e["url"], url=e["url"],
                    title=f"{ticker} {company} {form}: {desc or 'filing'}"[:240],
                    text=desc, author=company, published_at=e["published"],
                    metrics={"entity": f"US:{ticker}", "ticker": ticker, "market": "US", "form": form,
                             "items": codes, "category_hint": cats[0] if cats else ("IPO" if form.startswith("S-1") else "")},
                ))
        return out


# Halt reason codes (nasdaqtrader.com/Trader.aspx?id=TradeHaltCodes)
HALT_REASON = {
    "T1": "待公布重大消息", "T2": "消息已发布", "T3": "消息与恢复时间公布", "T5": "单只股票交易暂停",
    "T6": "异常市场活动", "T7": "波动暂停后仅恢复报价", "T8": "ETF 问题", "T12": "交易所要求补充信息",
    "H4": "不符合上市要求", "H9": "未按时提交定期报告", "H10": "SEC 暂停交易", "H11": "监管关注",
    "O1": "运营原因", "IPO1": "IPO 未开盘", "M1": "公司行动", "M2": "无报价", "LUDP": "波动熔断暂停",
    "LUDS": "波动熔断（直落）", "M": "波动熔断暂停（交易所挂牌证券）", "MWC1": "市场级熔断", "D": "退市",
}
# Halts that tell nothing about the company: no card by default (params.skip_codes replaces the list).
#   LUDP / LUDS / M / T5 / T7  volatility pauses (limit up-limit down and the single-stock pause before it):
#                              hundreds a day
#   M1  corporate action: placed the evening before a reverse split / symbol or CUSIP change takes effect and
#       lifted the next session — 12 of the top 16 stocks cards on 2026-12-21 (20:56 ET batch), again on 12-17
#   M2  quotation not available
# Codes are whole words. "M" is a code of its own (the volatility pause of an exchange-listed issue), not the
# M family: it never covered M1 / M2, and as a prefix it would also drop MWC1 (market-wide circuit breaker).
# lenses/stocks.yaml (halts.codes.routine) scores the same codes as routine for items stored before the skip.
ROUTINE_HALT_CODES = ("LUDP", "LUDS", "M", "M1", "M2", "T5", "T7")
NDAQ = "{http://www.nasdaqtrader.com/}"


def _us_eastern(date_s: str, time_s: str) -> datetime | None:
    """'12/14/2026', '13:20:41.726' (US Eastern) → UTC, with the US DST rule (no tzdata needed)."""
    try:
        d = datetime.strptime(f"{date_s} {time_s.split('.')[0]}", "%m/%d/%Y %H:%M:%S")
    except ValueError:
        return None
    def nth_sunday(month: int, n: int) -> datetime:
        first = datetime(d.year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    dst = nth_sunday(3, 2).replace(hour=2) <= d < nth_sunday(11, 1).replace(hour=2)
    return (d + timedelta(hours=4 if dst else 5)).replace(tzinfo=timezone.utc)


@register
class NasdaqHaltsSource(Source):
    """Nasdaq 交易暂停/停牌（美股全市场，含原因代码）"""

    name = "nasdaq_halts"
    layer = "fact"
    board = "stocks"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.skip_codes: set[str] = {str(c).strip().upper() for c in cfg.get("skip_codes", ROUTINE_HALT_CODES)}
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        resp = self.client.get("https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts")
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        cutoff, out = aware(since), []
        for it in root.iter("item"):
            g = lambda tag: (it.findtext(f"{NDAQ}{tag}") or "").strip()  # noqa: E731
            sym, code = g("IssueSymbol"), g("ReasonCode").upper()
            if not sym or code in self.skip_codes:
                continue
            ts = _us_eastern(g("HaltDate"), g("HaltTime"))
            if ts is None or ts < cutoff:
                continue
            reason = HALT_REASON.get(code, code)
            resume = " ".join(x for x in (g("ResumptionDate"), g("ResumptionTradeTime")) if x)
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=f"{sym}:{g('HaltDate')}:{g('HaltTime')}",
                url=f"https://www.nasdaqtrader.com/Trader.aspx?id=TradeHalts#{sym}",
                title=f"{sym} {g('IssueName')} 交易暂停：{reason}（{code}，{g('Market')}）",
                text=f"恢复交易：{resume}" if resume else "恢复时间未定",
                published_at=ts,
                metrics={"entity": f"US:{sym}", "ticker": sym, "market": "US", "halt_code": code,
                         "resumed": bool(resume), "category_hint": "停复牌"},
            ))
        return out
