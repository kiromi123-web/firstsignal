"""Stocks + crypto boards: entity clustering, rule scoring, LLM triage and cards.

These boards answer "what just happened that matters, and is it still early?" — event intel only.
No buy/sell/target-price/position advice is ever generated (securities-advice licensing; crypto is
self-use only because mainland China bans crypto business activities).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

from . import llm
from .cluster import build_event, cluster
from .lens import DEFAULT_LENS
from .models import Card, Event, RawItem, ScoreBreakdown
from .sources._http import aware
from .sources.market_quotes import upgrade

log = logging.getLogger("firstsignal.markets")

BOARDS = {"tech": "科技应用", "cn": "国内热点", "stocks": "股票", "crypto": "加密货币"}
MARKET_BOARDS = ("stocks", "crypto", "cn")
LENS_DIR = DEFAULT_LENS.parent
MARKET_VERSION = 2  # 2: plain-language headlines
BOARD_VERSIONS = {"cn": 5}  # per-board prompt version (cn 3: banded prompt, 4: facts + rubric, 5: who pays); others use MARKET_VERSION


def verdict_version(board: str) -> int:
    return BOARD_VERSIONS.get(board, MARKET_VERSION)
DISCLAIMER = "仅为公开信息整理，不构成任何投资建议。"
OPINION_SOURCES = {"polymarket"}  # what people bet will happen — a signal, never a fact or a second confirmation
HALT_TIERS = ("stated", "undisclosed", "routine")  # what a halt notice says about why trading stopped, best first
HALT_REASONS = {  # on the card, when the notice is not worth the category's full weight
    "undisclosed": "只有停牌通知，通知里没有说明公司层面的原因，同一标的当日也没有公告或行情印证：只按「发生了停牌」计分",
    "routine": "交易所代码属例行技术性停牌（公司行动生效前的暂停、波动熔断等）：停牌本身不计分",
}
HALT_NOTES = {  # told to the judge with the event, same cases
    "undisclosed": "注意：这是一条单独的停牌/复牌通知，材料里没有披露原因，同一标的当日也没有其他公告或行情。"
                   "按系统提示里「原因未披露的停牌」打分，不要猜测原因，并在 risk_zh 写明原因尚未披露。",
    "routine": "注意：这个停牌代码是交易所的例行技术性停牌（公司行动生效前的暂停、波动熔断等），不是公司层面的新消息，"
               "按例行披露打分。",
}
MOVE_BANDS = ("extreme", "ordinary", "routine")  # a quote with nothing that says why (stocks.yaml `moves`), best first
MOVE_REASONS = {  # on the card, with the ceiling
    "extreme": "只有行情，没有公告、新闻或说明原因的停牌：涨跌幅和成交额都很大，但原因不明，不到推送线",
    "ordinary": "只有行情，没有公告、新闻或说明原因的停牌：只说明「这只股票动了，原因不明」，是线索不是事件",
    "routine": "只有行情，且属于每天都有的例行波动（ST / 退市整理股、1 元以下的 A 股、1 美元以下的美股，或成交额极小）",
}
MOVE_NOTE = (  # told to the judge with the event
    "注意：这个事件里只有行情数据（涨跌幅、成交额），没有公告、新闻，也没有说明原因的停牌通知，材料里看不出股价为什么动。"
    "按系统提示里「只有行情、原因不明的股价异动」打分：只陈述涨跌幅和成交额，不要猜测或补充原因，category 选股价异动，"
    "并在 risk_zh 写明原因不明。金额照材料里的单位写（元、万元、亿元、港元、美元），不要换算，也不要改单位。")
ITEM_BOARDS = ("stocks",)  # boards whose verdicts record the items they were written on (item_ids, _items_fresh)


def board_of(item: RawItem) -> str:
    return (item.metrics or {}).get("board") or "tech"


class MarketLens:
    def __init__(self, spec: dict[str, Any]):
        self.name: str = spec["name"]
        self.board: str = spec.get("board", self.name)
        self.categories: dict[str, float] = {k: float(v) for k, v in (spec.get("categories") or {}).items()}
        # YAML turns bare tokens like 618 into ints → normalise every keyword to str
        self.keywords: dict[str, list[str]] = {str(c): [str(k) for k in (v or [])] for c, v in (spec.get("keywords") or {}).items()}
        self.authority: dict[str, float] = {k: float(v) for k, v in (spec.get("authority") or {}).items()}
        self.routine: list[str] = [str(r).lower() for r in spec.get("routine") or []]
        # halts (stocks.yaml): a halt notice scores by what is known about why trading stopped
        halts = spec.get("halts") or {}
        self.halt_category: str = str(halts.get("category") or "")
        self.halt_codes: dict[str, set[str]] = {t: {str(c).upper() for c in codes or []}
                                                for t, codes in (halts.get("codes") or {}).items()}
        self.halt_causes: list[str] = [str(k).lower() for k in halts.get("cause_keywords") or []]
        self.halt_rules: dict[str, dict[str, float]] = {
            t: {k: float(v) for k, v in (halts.get(t) or {}).items()} for t in ("undisclosed", "routine")}
        # moves (stocks.yaml): a quote with nothing that says why it moved is a pointer, not an event
        moves = spec.get("moves") or {}
        self.move_sources: set[str] = {str(s) for s in moves.get("sources") or []}
        self.move_category: str = str(moves.get("category") or "")
        self.move_rules: dict[str, dict[str, Any]] = {b: dict(moves.get(b) or {}) for b in MOVE_BANDS}
        self.move_name = re.compile(str(self.move_rules["routine"]["name"])) if self.move_rules["routine"].get("name") else None
        attach = moves.get("attach") or {}
        self.attach_hours: float = float(attach.get("hours") or 0)
        self.attach_skip_weekend: bool = bool(attach.get("skip_weekend"))

    @classmethod
    def load(cls, board: str) -> "MarketLens":
        return cls(yaml.safe_load((LENS_DIR / f"{board}.yaml").read_text(encoding="utf-8")))

    def _notice_tier(self, it: RawItem) -> str:
        code = it.metrics.get("halt_code")
        if code is not None:  # an exchange code (nasdaq_halts) is all the notice says
            code = str(code).strip().upper()
            return next((t for t in ("routine", "stated") if code in self.halt_codes.get(t, ())), "undisclosed")
        title = it.title.lower()
        return "stated" if any(k in title for k in self.halt_causes) else "undisclosed"

    def halt(self, ev: Event) -> tuple[str, bool] | None:
        """(tier, alone) for an event that holds a halt notice; None for every other event, which nothing here
        touches. tier: what its notices say about why trading stopped, the best of them — "stated" (the
        exchange's code or the title gives a cause), "undisclosed", "routine" (technical by the exchange's own
        code). alone: every item is a halt notice — no filing, announcement or price move in the cluster
        (bettors' odds are not company)."""
        if not self.halt_category:
            return None
        notices = [it for it in ev.items if it.metrics.get("category_hint") == self.halt_category]
        if not notices:
            return None
        tier = min((self._notice_tier(it) for it in notices), key=HALT_TIERS.index)
        alone = all(it.metrics.get("category_hint") == self.halt_category or it.source in OPINION_SOURCES
                    for it in ev.items)
        return tier, alone

    def halt_stamp(self, ev: Event) -> str | None:
        """What a verdict on a halt event was given on (kept in it as `_halt`, see _halt_fresh): the tier, with a
        "+" when the notice has company in the cluster."""
        halt = self.halt(ev)
        return halt and halt[0] + ("" if halt[1] else "+")

    def halt_cap(self, ev: Event) -> float | None:
        """The highest stored score of a halt notice that stands alone without a cause (None: no ceiling)."""
        halt = self.halt(ev)
        return self.halt_rules.get(halt[0], {}).get("cap") if halt and halt[1] else None

    def is_quote(self, it: RawItem) -> bool:
        """A price move as price_moves / polygon_movers report it: what moved and by how much, never why."""
        return it.source in self.move_sources and it.metrics.get("change_pct") is not None

    def is_company(self, it: RawItem) -> bool:
        """Anything the issuer, an exchange or a newsroom published (a halt notice too): not a quote, not odds."""
        return it.source not in self.move_sources and it.source not in OPINION_SOURCES

    def is_reason(self, it: RawItem) -> bool:
        """Can say why a price moved: a filing, an announcement, a news item, a halt notice with a stated cause."""
        if not self.is_company(it):
            return False
        return it.metrics.get("category_hint") != self.halt_category or not self.halt_category \
            or self._notice_tier(it) == "stated"

    def quote_band(self, it: RawItem) -> str:
        """routine / ordinary / extreme for one quote (stocks.yaml `moves`), from its metrics: price and amount in
        `currency` (sources/market_quotes.py; an item stored before 2026-12-21 goes through its upgrade() first).
        A threshold whose number the quote does not carry is not applied."""
        m, routine, extreme = it.metrics, self.move_rules["routine"], self.move_rules["extreme"]
        cur = str(m.get("currency") or "")
        price, amount = m.get("price"), m.get("amount")
        name = str(m.get("name") or it.title.split("（")[0])
        if m.get("market") == "CN" and self.move_name is not None and self.move_name.search(name):
            return "routine"
        if price is not None and float(price) < float((routine.get("max_price") or {}).get(cur, 0)):
            return "routine"
        if amount is not None and float(amount) < float((routine.get("max_turnover") or {}).get(cur, 0)):
            return "routine"
        floor = (extreme.get("min_turnover") or {}).get(cur)
        if amount is not None and floor is not None and extreme.get("min_pct") is not None \
                and abs(float(m["change_pct"])) >= float(extreme["min_pct"]) and float(amount) >= float(floor):
            return "extreme"
        return "ordinary"

    def move(self, ev: Event) -> tuple[str, bool] | None:
        """(band, lone) for an event that holds a quote; None for every other event, which nothing here touches.
        band: the best of its quotes'. lone: nothing in the event says why the price moved — only quotes, bettors'
        odds and halt notices without a cause."""
        quotes = [it for it in ev.items if self.is_quote(it)]
        if not quotes:
            return None
        band = min((self.quote_band(q) for q in quotes), key=MOVE_BANDS.index)
        return band, not any(self.is_reason(it) for it in ev.items)

    def move_stamp(self, ev: Event) -> str | None:
        """What a verdict on an event with a quote was given on (kept in it as `_move`, see _move_fresh): "lone",
        or "+" when the event also holds something that says why."""
        move = self.move(ev)
        return move and ("lone" if move[1] else "+")

    def move_cap(self, ev: Event) -> float | None:
        """The highest stored score of an event that holds a quote and nothing that says why (None: no ceiling).
        A halt notice without a cause in it keeps its own ceiling when that is the higher one."""
        move = self.move(ev)
        if not move or not move[1] or self.move_rules[move[0]].get("cap") is None:
            return None
        caps = [float(self.move_rules[move[0]]["cap"])]
        if self.halt_category:
            caps += [self.halt_rules[t]["cap"] for it in ev.items if it.metrics.get("category_hint") == self.halt_category
                     for t in [self._notice_tier(it)] if "cap" in self.halt_rules.get(t, {})]
        return max(caps)

    def ceiling(self, ev: Event) -> float | None:
        """The ceiling the event's score is held under after the verdict, if any (cap_halt / cap_move)."""
        caps = [c for c in (self.halt_cap(ev), self.move_cap(ev)) if c is not None]
        return min(caps) if caps else None

    def _points(self, cat: str, halt: tuple[str, bool] | None) -> float:
        full = self.categories.get(cat, 0.0)
        if halt is None or cat != self.halt_category or halt[0] == "stated" or (halt[0] == "undisclosed" and not halt[1]):
            return full
        return min(full, self.halt_rules[halt[0]].get("points", full))

    def category(self, ev: Event) -> str:
        hints = [it.metrics.get("category_hint") for it in ev.items if it.metrics.get("category_hint")]
        halt = self.halt(ev)
        best = max(hints, key=lambda h: self._points(h, halt), default=None)
        if best:
            return best
        text = " ".join(f"{it.title} {it.text[:300]}" for it in ev.items).lower()
        hits = [c for c, kws in self.keywords.items() if any(k.lower() in text for k in kws)]
        return max(hits, key=lambda c: self.categories.get(c, 0), default="其他")

    def score(self, ev: Event, now: datetime) -> ScoreBreakdown:
        comp: dict[str, float] = {}
        pen: dict[str, float] = {}
        reasons: list[str] = []
        cat = self.category(ev)
        halt = self.halt(ev)
        comp["category"] = min(35.0, self._points(cat, halt))
        reasons.append(f"事件类型：{cat}（+{comp['category']:.0f}）")
        if halt and cat == self.halt_category and comp["category"] < self.categories.get(cat, 0.0):
            reasons.append(HALT_REASONS[halt[0]])
        srcs = sorted({it.source for it in ev.items})
        comp["authority"] = min(20.0, max((self.authority.get(s, 8.0) for s in srcs), default=0.0))
        reasons.append(f"信源：{'、'.join(srcs)}（+{comp['authority']:.0f}）")
        latest = max(aware(it.published_at) for it in ev.items)
        age_h = max(0.0, (now - latest).total_seconds() / 3600)
        comp["freshness"] = round(15 * max(0.0, 1 - age_h / 48), 1)
        reasons.append(f"时效：{age_h:.1f} 小时前（+{comp['freshness']:.0f}）")
        facts = [s for s in srcs if s not in OPINION_SOURCES]  # bettors' odds do not confirm that something happened
        if len(facts) > 1:
            comp["confirm"] = min(15.0, 6.0 * (len(facts) - 1))
            reasons.append(f"多源印证：{len(facts)} 个信源（+{comp['confirm']:.0f}）")
        heat = max((float(it.metrics.get("heat") or 0) for it in ev.items), default=0.0)
        if heat:
            comp["heat"] = min(15.0, round(heat, 1))
            reasons.append(f"热度/规模（+{comp['heat']:.0f}）")
        # the title of a coded halt notice is our own wording of the exchange's code, not the company's: T12
        # 「交易所要求补充信息」 was taken for a 补充公告 and lost 15 points (39.7, under a notice with no cause at all)
        text = " ".join(it.title for it in ev.items if not (halt and it.metrics.get("halt_code") is not None)).lower()
        if any(r in text for r in self.routine):
            pen["routine"] = -15.0
            reasons.append("例行/软文（-15）")
        total = max(0.0, min(100.0, sum(comp.values()) + sum(pen.values())))
        return ScoreBreakdown(components=comp, penalties=pen, total=round(total, 1), reasons=reasons,
                              barrier_type=cat)


def _authority_first(lens: MarketLens):
    return lambda it: (-lens.authority.get(it.source, 8.0), aware(it.published_at))


def _day(it: RawItem) -> str:
    return f"{aware(it.published_at).astimezone(timezone.utc):%Y%m%d}"


def gap_hours(a: datetime, b: datetime, skip_weekend: bool = False) -> float:
    """Hours from `a` to `b`; with `skip_weekend`, Saturdays and Sundays (UTC) are not counted: no market trades
    then, and Friday evening's announcement meets its price on Monday."""
    a, b = aware(a).astimezone(timezone.utc), aware(b).astimezone(timezone.utc)
    hours = (b - a).total_seconds() / 3600
    day = a.replace(hour=0, minute=0, second=0, microsecond=0)
    while skip_weekend and day < b:
        if day.weekday() >= 5:
            hours -= max(0.0, (min(b, day + timedelta(days=1)) - max(a, day)).total_seconds() / 3600)
        day += timedelta(days=1)
    return hours


def quote_days(pool: list[RawItem], lens: MarketLens) -> list[str]:
    """For the items of ONE ticker: the UTC day of the event each belongs to. Its own for every item, but for a
    quote on a day without a company item (stocks.yaml `moves.attach`): that one belongs to the day of the
    ticker's latest filing / announcement / news item / stated halt published before it, if the gap is within
    the bound. Only quotes move, never to a later item; the latest one before decides, in bound or not."""
    days = [_day(it) for it in pool]
    if not lens.attach_hours:
        return days
    company = {d for it, d in zip(pool, days) if lens.is_company(it)}
    reasons = sorted((aware(it.published_at), d) for it, d in zip(pool, days) if lens.is_reason(it))
    for n, it in enumerate(pool):
        if lens.is_quote(it) and days[n] not in company:
            before = [r for r in reasons if r[0] < aware(it.published_at)]
            if before and gap_hours(before[-1][0], it.published_at, lens.attach_skip_weekend) <= lens.attach_hours:
                days[n] = before[-1][1]
    return days


def cluster_market(items: list[RawItem], lens: MarketLens, context: list[RawItem] | tuple = ()) -> list[Event]:
    """Same entity (ticker / coin) on the same UTC day → one event; everything else by URL/title.

    The day is each post's own: keyed by the window's first day instead, one ticker's 48h window was
    re-keyed every day as it slid, so yesterday's card held today's posts and today's card repeated them
    (JUNS 12-17 ⊃ JUNS 12-18), and two days' unrelated news shared a card. The same event across days is
    joined by the story merge (stories.py), which the judge confirms.

    One exception, on a lens with `moves.attach` (stocks): a quote on a day without a company item belongs to
    the event of the announcement it follows (quote_days). An 8-K after the US close and the move at the next
    open, a notice at 22:00 HKT and the next morning's move were two cards, the second one a quote with no reason.
    `context`: the board's items from before the scan window (run_boards). They make no event of their own. They
    say where a quote of the window belongs, as the window slides past its announcement, and an event that holds
    a quote keeps the items of its day that have left the window: without them a filing-and-reaction card ended
    its last hours as a quote alone. Every item is still in exactly one event; an event without a quote is the
    window's items of its day, as before."""
    home: dict[int, str] = {}  # id(item) → day of its event, for the tickers that have a quote
    older: dict[tuple[str, str], list[RawItem]] = defaultdict(list)  # (ticker, day) → its items from before the window
    if lens.attach_hours:
        pools: dict[str, list[RawItem]] = defaultdict(list)
        for it in items:
            if (ent := (it.metrics or {}).get("entity")):
                pools[ent].append(it)
        inside = {(it.source, it.external_id) for it in items}
        before: dict[str, list[RawItem]] = defaultdict(list)
        for it in context:
            ent = (it.metrics or {}).get("entity")
            if ent in pools and (it.source, it.external_id) not in inside:
                before[ent].append(it)
        for ent, its in pools.items():
            pool = its + before.get(ent, [])
            if any(lens.is_quote(it) for it in pool):
                for it, day in zip(pool, quote_days(pool, lens)):
                    home[id(it)] = day
                for it in before.get(ent, []):
                    older[(ent, home[id(it)])].append(it)
    by_entity: dict[tuple[str, str], list[RawItem]] = defaultdict(list)
    rest: list[RawItem] = []
    for it in items:
        ent = (it.metrics or {}).get("entity")
        (by_entity[(ent, home.get(id(it)) or _day(it))].append(it) if ent else rest.append(it))
    events: list[Event] = []
    for (ent, day), its in by_entity.items():
        if older.get((ent, day)) and any(lens.is_quote(it) for it in its + older[(ent, day)]):
            its = its + older[(ent, day)]
        ev = build_event(f"mk:{ent}:{day}", its)
        ev.title = sorted(its, key=_authority_first(lens))[0].title
        ev.entities = [ent]
        events.append(ev)
    events += cluster(rest, topics=False)
    for ev in events:
        ev.board = lens.board
    return events


SYSTEMS = {
    # Banded score table + worked examples, tuned for DeepSeek Flash against a stronger reference model
    # (2026-12-18). A text file so the evaluated wording ships byte-for-byte.
    "cn": (Path(__file__).parent / "prompts" / "cn_hot.txt").read_text(encoding="utf-8").rstrip("\n") + "\n",
    "stocks": (
        "你是股票市场事件情报分析员，服务中文读者，覆盖美股、港股、A 股。任务：判断事件的信息价值，并用中文讲清楚。\n"
        "opportunity_score（0–100）= 信息价值 = 事件重要性（是否可能实质影响公司基本面或股价）× 时效（越早越高）"
        "× 信息差（英文一手披露、中文媒体尚未广泛报道时更高）。例行披露 ≤20；小公司常规合同/人事 30–45；"
        "知名公司的业绩大幅偏离、重大并购、监管处罚、破产 ≥70。\n"
        # 2026-12-21: 「停牌待公布重大消息」 stood in the ≥70 list and a bare Nasdaq M1 notice got 72 with the
        # verdict's own text saying 「目前只有停牌代码，没有具体事项内容，无法判断事件性质」. No version bump: stored
        # verdicts on other events stand; halt verdicts are tracked per event (_halt_fresh).
        "停牌、复牌按「已经知道的停牌原因」打分，不按停牌这件事本身：公告、交易所代码或同一事件的其他材料说明了原因"
        "（筹划重组或控制权变更、交易所要求补充信息、监管调查、不符合上市要求等）时，按这个原因的重要性打分；"
        "原因未披露的停牌（只有一条停牌或复牌通知，没有公告、没有行情印证，包括只写「待公布重大消息」）≤40，"
        "其中知名大公司可到 50；公司行动类的技术性停牌（并股、更换代码生效前的例行暂停，如 Nasdaq 的 M1/M2）"
        "和波动熔断 ≤15。不要因为「可能有大事」给高分。\n"
        # 2026-12-21: 28 of the top 40 cards held nothing but a quote, verdicts 35–78 («单日暴涨 474%»), and the
        # amounts came without a unit: 「成交额 452」 (万元) became 「成交仅 270 元」. No version bump: verdicts on
        # events with a quote are tracked per event (_move_fresh).
        "只有行情、原因不明的股价异动（材料里只有涨跌幅和成交额，没有公告、新闻，也没有说明原因的停牌）只说明"
        "「这只股票动了，原因不明」，是一条线索，不是事件：一般 ≤40；单日涨跌 50% 以上且成交额很大"
        "（数千万美元、数亿港元或数亿元人民币以上）可到 55；ST、*ST、退市整理股，股价低于 1 元的 A 股，"
        "1 美元以下的美股，以及成交额极小的股票，涨跌是每天都有的例行波动，≤15。不要因为涨跌幅大就猜测背后有大事。"
        "材料里有公告或新闻说明原因时，按那件事的重要性打分，行情只是印证。"
        "成交额、现价都带单位（元、万元、亿元、港元、美元），照材料里的单位写，不要换算，也不要改单位。\n"
        "严格合规：只陈述事实和可验证的后续节点，绝不给出买入、卖出、持有、目标价、仓位、涨跌预测等投资建议。\n"
    ),
    "crypto": (
        "你是加密货币市场事件情报分析员，服务中文读者。任务：判断事件的信息价值，并用中文讲清楚。\n"
        "opportunity_score（0–100）= 信息价值 = 重要性 × 时效 × 信息差。币安/Coinbase/Upbit 新上币、大额安全事件、"
        "监管动作、头部协议资金大幅异动 高；小币热搜、软文、价格预测 低。识别诈骗、拉盘出货、假公告，写进 risk_zh。\n"
        "严格合规：不给出买卖、杠杆、仓位、价格预测建议，不提供规避监管或出入金的方法；"
        "risk_zh 最后一句注明国内禁止虚拟货币相关业务活动。\n"
    ),
}
OUTPUT_SPEC = (
    "读者是普通用户：所有中文字段用大白话；专业术语（8-K、TVL、停牌代码、ST、可转债等）要换成白话或加一句解释；"
    "不知名的公司/币种要说明它是做什么的（如「美国生物药公司 XX（代码）」）。\n"
    "只输出 JSON：{{{checks}\"headline_zh\": \"≤28 字，含公司/币种名与代码，说清发生了什么\", \"one_liner_zh\": \"≤60 字\", "
    "\"opportunity_score\": 0-100 整数, \"category\": \"从 [{cats}] 中选一个\", \"what_happened_zh\": \"发生了什么\", "
    "\"why_matters_zh\": \"为什么值得注意\", \"watch_points_zh\": [\"2-3 条后续可验证的事实节点\"], "
    "\"affected_zh\": \"相关公司/币种/板块\", \"risk_zh\": \"信息本身的不确定性与风险\", "
    "\"claim_status\": \"官方公告 / 媒体报道 / 传闻\"}}"
)
# cn: the judge fills in facts (prompts/cn_hot.txt), cn_rubric() scores them. Until 2026-12-20 the judge picked a
# number from a banded table with worked examples: 62 was given 205 times, 12 439 times, and a ¥4 亿 platform fine
# (llm 62, four hot lists) outranked a new game character everyone was about to look up (llm 64, one list).
CN_CHECKS_SPEC = ("\"checks\": {{\"kind\": \"\", \"intent\": \"\", \"audience\": \"\", \"action\": \"\", "
                  "\"window\": \"\", \"payer\": \"\", \"offer\": \"\", \"earn\": \"\", \"concrete\": \"\", \"risk\": \"\", \"strength\": 0}}, ")
# Calibrated on the 2026-12-17..20 events (3 239): with 「有一些」 worth +4 and 「多条」 +8, 301 of them reached 60
# (a JOJO fan edit, a Porsche CEO's remark); now 96 do, and 263 reach 50 (282 before) — the same volume, other leads.
# 2026-12-22 (owner): game / anime content and 「去哪玩」 guides are not leads. Their base keeps them under
# candidate_score (50) with every other fact at its best and the full rule nudge.
CN_BASE = {"消费决策": 34, "大件行情": 4, "游戏动漫": 4, "AI 玩法": 34, "AI 资讯": 8, "生活攻略": 4, "科普知识": 22, "公司新闻": 16,
           "政策监管": 14, "社会新闻": 8, "娱乐闲聊": 8, "财经行情": 8}
# checks.earn: what one person without stock, a shop or a following can be paid for because of this lead. Being
# looked up is not enough: on 2026-12-22 the owner found the feed full of cars, gold and fuel prices, phone launches
# and AI opinions, all of them 「明显」 searches with 「多条」 to write. Anything but 「能收钱」 stays under
# candidate_score, whatever the rest says.
CN_EARN = {"能收钱": 8, "只能蹭流量": 0, "没有": -10}
CN_EARN_CAP = 40  # + the rule nudge (at most 6) < 50
CN_INTENT = {"明显": 12, "有一些": 0, "没有": -10}  # only a clear 「值不值、怎么选」 search lifts a lead over the line
CN_AUDIENCE = {"大众": 4, "大圈子": 2, "小圈子": -4}
CN_ACTION = {"多条": 6, "一条": 2, "只能转述": -8}
CN_WINDOW = {"有": 4}
CN_CONCRETE = {"有": 2}
# checks.risk (disaster, crime, politics, a fined company…) is a tag since 2026-12-20, not points (it was -15)
CN_RISK_TAG = "标签：借这个热点做生意可能翻车（研判判定，不影响分数）"


def cn_rubric(checks: dict[str, Any]) -> tuple[int, dict[str, float]] | None:
    """cn opportunity score 0-100 + the points behind it; None if `kind` is missing or unknown."""
    kind = llm._pick(str(checks.get("kind") or "").replace("AI玩法", "AI 玩法"), CN_BASE)
    if kind is None:
        return None
    parts: dict[str, float] = {"base": CN_BASE[kind]}
    for key, table in (("intent", CN_INTENT), ("audience", CN_AUDIENCE), ("action", CN_ACTION),
                       ("window", CN_WINDOW), ("concrete", CN_CONCRETE)):
        if (v := llm._pick(checks.get(key), table)):
            parts[key] = table[v]
    try:
        parts["strength"] = max(0, min(9, int(float(checks.get("strength")))))
    except (TypeError, ValueError):
        parts["strength"] = 4
    earn = llm._pick(checks.get("earn"), CN_EARN)
    if earn:
        parts["earn"] = CN_EARN[earn]
    # 「能收钱」 has to name who pays and for what
    named = all(len(str(checks.get(k) or "").strip()) >= 2 and str(checks[k]).strip() not in ("没有", "不适用", "不知道")
                for k in ("payer", "offer"))
    paid = earn == "能收钱" and named
    if paid and kind != "游戏动漫":  # somebody pays (filling in tax forms): what sort of news it came from does not matter
        parts["base"] = max(parts["base"], CN_BASE["消费决策"])
    total = sum(parts.values())
    if not paid and total > CN_EARN_CAP:
        parts["no_payer"] = CN_EARN_CAP - total
        total = CN_EARN_CAP
    return int(max(1 + parts["strength"], min(100, total))), parts


_ADVICE = re.compile(r"建议(买入|卖出|持有|加仓|减仓|做多|做空)|目标价|止损|抄底|梭哈")


_CJK_QUOTE = re.compile(r'(?<=[\u3000-\u9fff\uff00-\uffef])"|"(?=[\u3000-\u9fff\uff00-\uffef])')


def loads_lenient(raw: str) -> dict | None:
    """Parse the first JSON object in a model reply; repair ASCII quotes the model put inside Chinese text."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    s = m.group(0)
    try:
        return json.loads(s)
    except ValueError:
        pass
    # keep structural quotes (next to : , { } [ ] or whitespace); turn quotes glued to CJK text into 「」-ish quotes
    fixed = re.sub(r'(?<=[^\s:,{\[])"(?=[^\s:,}\]])', "＂", s)
    fixed = _CJK_QUOTE.sub("＂", fixed) if fixed == s else fixed
    try:
        return json.loads(fixed)
    except ValueError:
        return None


def _prompt(ev: Event, bd: ScoreBreakdown) -> str:
    lines = [f"板块：{BOARDS[ev.board]}", f"事件：{ev.title}", f"规则判定类型：{bd.barrier_type}"]
    for it in ev.items[:6]:
        meta = {k: v for k, v in it.metrics.items() if k in ("ticker", "market", "form", "items", "halt_code",
                                                            "exchange", "amount_usd", "tvl", "change_1d",
                                                            "change_24h", "mcap_rank", "hk_category",
                                                            "probability", "volume_24h")}
        lines.append(f"- [{it.source}] {it.title} {it.url}\n  {(it.text or '')[:600]}\n  {json.dumps(meta, ensure_ascii=False)}")
    if any(it.source in OPINION_SOURCES for it in ev.items):
        lines.append("注意：来源 polymarket 是预测市场，上面的概率只代表下注者的看法，不是已经发生的事实。"
                     "只能写成「预测市场押注的概率是 X%」，不能据此写成事情已经发生，也不能当成涨跌或买卖判断；"
                     "只有 polymarket 一个来源时 claim_status 写「预测市场押注」。")
    return "\n".join(lines)


def judge(ev: Event, bd: ScoreBreakdown, lens: MarketLens, client: httpx.Client | None = None) -> dict | None:
    system = SYSTEMS[lens.board] + OUTPUT_SPEC.format(cats="/".join(lens.categories),
                                                      checks=CN_CHECKS_SPEC.format() if lens.board == "cn" else "")
    user = _prompt(ev, bd)
    halt = lens.halt(ev)
    if halt and halt[1] and halt[0] in HALT_NOTES:  # what the rules know about a lone halt notice
        user += "\n" + HALT_NOTES[halt[0]]
    move = lens.move(ev)
    if move and move[1]:  # … and about a quote with nothing that says why
        user += "\n" + MOVE_NOTE
    try:
        raw = llm._call(user, client, system=system, max_tokens=1500)
        data = loads_lenient(raw)
    except Exception as e:
        log.warning("market judge %s failed: %s", ev.id, e)
        return None
    if not isinstance(data, dict) or not data.get("headline_zh"):
        return None
    try:
        data["opportunity_score"] = max(0, min(100, int(float(data.get("opportunity_score")))))
    except (TypeError, ValueError):
        data["opportunity_score"] = None
    if lens.board == "cn":  # the facts decide, not a number the model picked
        checks = data.get("checks")
        rub = cn_rubric(checks) if isinstance(checks, dict) else None
        if rub is None:
            return None  # no usable facts: judged again next run
        data["opportunity_score"], data["score_parts"] = rub
        data["checks"] = {str(k): str(v)[:80] for k, v in list(checks.items())[:10]}
    wp = data.get("watch_points_zh") or []
    data["watch_points_zh"] = [wp] if isinstance(wp, str) else [str(x) for x in wp][:4]
    # Belt and braces: strip any sentence that slipped into advice territory.
    for k in ("one_liner_zh", "why_matters_zh", "what_happened_zh"):
        if isinstance(data.get(k), str) and _ADVICE.search(data[k]):
            data[k] = "；".join(s for s in re.split(r"[；。]", data[k]) if s and not _ADVICE.search(s))
    data["board"] = ev.board
    return data


NUDGE_BOARDS = ("cn",)  # verdict + a small nudge from the rule score (llm.rule_nudge), like tech


def blend(bd: ScoreBreakdown, extra: dict | None, lens: MarketLens, weight: float = 0.6) -> None:
    """Put the verdict on the event (in place). `bd.total` must be the rule score (cn: kept in components["rule"]).
    cn: verdict + at most ±6 from the rule score. Its rule score is heat × reach (hot lists, sources): at 40% it
    carried platform fines and accident reports that sit on four lists above the leads one community list found.
    stocks / crypto: 0.4 × rule + 0.6 × verdict."""
    if not extra or extra.get("opportunity_score") is None:
        return
    rule, s = bd.total, extra["opportunity_score"]
    if lens.board in NUDGE_BOARDS:
        nudge = llm.rule_nudge(rule)
        bd.total = round(max(0.0, min(100.0, s + nudge)), 1)
        bd.reasons.insert(0, f"LLM 研判：{s} 分，规则分 {rule:.0f} 微调 {nudge:+.1f} — {extra.get('one_liner_zh', '')}")
        bd.components["rule"] = round(float(rule), 1)  # the detail view shows it as 「规则分（只微调 ±6）」
    else:
        bd.total = round((1 - weight) * rule + weight * s, 1)
        bd.reasons.insert(0, f"LLM 研判：{s} 分（规则 {rule:.0f} × {1 - weight:.1f} + LLM × {weight:.1f}）"
                             f" — {extra.get('one_liner_zh', '')}")
    bd.components["llm"] = float(s)
    if lens.board == "cn" and llm._pick((extra.get("checks") or {}).get("risk"), ("是",)):
        bd.reasons.append(CN_RISK_TAG)
    if extra.get("category") in lens.categories:
        bd.barrier_type = extra["category"]


def rule_score_of(bd: ScoreBreakdown) -> float:
    """The rule part of a stored market event's score: components["rule"] since 2026-12-20 (cn), otherwise the
    rule components (everything but the verdict) and the routine penalty, as MarketLens.score added them."""
    if "rule" in bd.components:
        return float(bd.components["rule"])
    total = sum(v for k, v in bd.components.items() if k != "llm") + bd.penalties.get("routine", 0.0)
    return round(max(0.0, min(100.0, total)), 1)


def cap_halt(bd: ScoreBreakdown, ev: Event, lens: MarketLens) -> None:
    """Hold a lone halt notice without a cause under the lens's ceiling for it (in place), after the verdict: with
    0.6 of the score from a judge that has nothing but the notice to go on, the rule part alone moves a 65 to 59.
    Kept as penalties["halt_cap"], outside the rule part (rule_score_of)."""
    cap = lens.halt_cap(ev)
    if cap is not None and bd.total > cap:
        bd.penalties["halt_cap"] = round(cap - bd.total, 1)
        bd.total = cap
        bd.reasons.append(f"停牌封顶：只有停牌通知，没有公司层面的原因可判断，最高 {cap:.0f} 分（同一标的当日出现公告或行情后解除）")


def _halt_fresh(cached: dict, stamp: str | None) -> bool:
    """Does a verdict still hold for what the event's halt notice says now (`stamp` = MarketLens.halt_stamp)?
    Verdicts are stamped since 2026-12-21: a lone notice that got a cause or company in its cluster is judged
    again, on what is known now. An unstamped verdict is from the prompt that put any halt at 70+: it stands
    (nothing changed for the event) unless the event is a lone notice with no cause. A technical halt is not
    judged again: its ceiling decides."""
    if stamp is None or stamp == "routine":
        return True
    if "_halt" in cached:
        return cached["_halt"] == stamp
    return stamp != "undisclosed"


def cap_move(bd: ScoreBreakdown, ev: Event, lens: MarketLens) -> None:
    """Hold an event with a quote and nothing that says why under its band's ceiling (in place), after the verdict,
    like cap_halt: a quote alone scores 62 by rule (股价异动 18, source 14, heat 15, freshness 15) and its judge has a
    percentage to go on. Kept as penalties["move_cap"], outside the rule part (rule_score_of)."""
    cap = lens.move_cap(ev)
    if cap is not None and bd.total > cap:
        bd.penalties["move_cap"] = round(cap - bd.total, 1)
        bd.total = cap
        bd.reasons.append(f"异动封顶：{MOVE_REASONS[lens.move(ev)[0]]}，最高 {cap:.0f} 分（同一标的出现公告、新闻或说明原因的停牌后解除）")


def _move_fresh(cached: dict, stamp: str | None, category: str = "") -> bool:
    """Does a verdict still hold for what the event holds next to its quote now (`stamp` = MarketLens.move_stamp)?
    Verdicts are stamped since 2026-12-21: a quote that got its filing is judged again on both, and the other way
    round. An unstamped verdict stands, unless nothing in the event says why the price moved and the verdict is
    about something else than a price move (`category`: the lens's own for one): a halt, a filing, a deal that the
    event does not hold — written for items that have left it, or for a halt notice by the prompt that put any
    halt at 70+."""
    if stamp is None:
        return True
    if "_move" in cached:
        return cached["_move"] == stamp
    return stamp != "lone" or not category or cached.get("category") == category


def item_ids(items: list) -> list[str]:
    """One short id per item of an event (RawItem, or its stored dict): source, URL and publication time. Not the
    title: a quote's changes through the day. Not the URL alone: a quote page carries a new item every day."""
    out = []
    for it in items:
        src, url, at = (it.get("source"), it.get("url"), it.get("published_at")) if isinstance(it, dict) \
            else (it.source, it.url, it.published_at)
        at = at if isinstance(at, datetime) else datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        out.append(hashlib.sha1(f"{src}|{url}|{aware(at).astimezone(timezone.utc):%Y%m%dT%H%M%S}".encode()).hexdigest()[:10])
    return out


def _items_fresh(cached: dict, ids: list[str] | None) -> bool:
    """The items a verdict was written on (`_items`, recorded since 2026-12-21 on ITEM_BOARDS) are all still in the
    event. The count alone (_fresh) passed a card whose halt notice had left the scan window and whose quote had
    come in: one item, as when it was judged, and a headline about a halt it no longer held."""
    based = cached.get("_items")
    return ids is None or not isinstance(based, list) or set(based) <= set(ids)


def verdict_fresh(cached: dict, ev: Event, lens: MarketLens) -> bool:
    """A stored verdict still holds for the event as it is now: the prompt's version, the items it was written on
    (all still there, and not many more), what its halt notice and its quote stand next to."""
    return (_fresh(cached, len(ev.items), lens.board, lens.halt_stamp(ev))
            and "_stale" not in cached and _move_fresh(cached, lens.move_stamp(ev), lens.move_category)
            and (lens.board not in ITEM_BOARDS or _items_fresh(cached, item_ids(ev.items))))


def stamp_verdict(verdict: dict, ev: Event, lens: MarketLens, items: list | None = None) -> dict:
    """Record on a new verdict what it was given on (in place). `items`: the event's full item list when `ev`
    holds only the head of it (rejudge_stored)."""
    items = ev.items if items is None else items
    verdict.update(_n_items=len(items), _v=verdict_version(lens.board))
    if (stamp := lens.halt_stamp(ev)):
        verdict["_halt"] = stamp
    if (stamp := lens.move_stamp(ev)):
        verdict["_move"] = stamp
    if lens.board in ITEM_BOARDS:
        verdict["_items"] = item_ids(items)
    return verdict


def _save_scored(store, row, bd: ScoreBreakdown, verdict: dict | None) -> None:
    with store.conn:
        store.conn.execute("UPDATE events SET score=?, barrier_type=?, breakdown_json=?, llm_json=? WHERE id=?",
                           (bd.total, bd.barrier_type, bd.model_dump_json(),
                            json.dumps(verdict, ensure_ascii=False) if verdict is not None else row["llm_json"], row["id"]))


def _rule_part(stored: ScoreBreakdown) -> ScoreBreakdown:
    """The rule part of a stored market event's breakdown: no verdict, none of what is put on after it."""
    return stored.model_copy(deep=True, update={
        "total": rule_score_of(stored),
        "components": {k: v for k, v in stored.components.items() if k not in ("llm", "rule")},
        "penalties": {k: v for k, v in stored.penalties.items() if k not in ("unjudged", "halt_cap", "move_cap")},
        "reasons": [r for r in stored.reasons if not r.startswith(("LLM 研判", "待 LLM 研判", "停牌封顶", "异动封顶"))]})


def _stored_full(store, row, lens: MarketLens) -> Event:
    """A stored event with every item and its text. A quote gets the text of its own day (a quote page's URL
    carries one item per day, and pipeline._stored_event takes the longest text under the URL) with the amount's
    unit, and the metrics the source gives it now (market_quotes.upgrade)."""
    from .pipeline import _stored_event  # local import: pipeline imports this module

    ev = _stored_event(store, row, head=10 ** 6)[0]
    for n, it in enumerate(ev.items):
        if it.source in lens.move_sources:
            raw = store.conn.execute(
                "SELECT external_id, text FROM raw_items WHERE source=? AND url=? AND published_at=?",
                (it.source, it.url, aware(it.published_at).astimezone(timezone.utc).isoformat())).fetchone()
            ev.items[n] = upgrade(it.model_copy(update={"external_id": raw["external_id"] if raw else it.external_id,
                                                        "text": (raw["text"] if raw else "") or ""}))
    return ev


_STORED = ("SELECT id, canonical_key, title, score, breakdown_json, first_seen, first_source, items_json, llm_json, board,"
           " updated_at, merged_into FROM events")


def _utc(dt: datetime) -> str:
    return aware(dt).astimezone(timezone.utc).isoformat()


def _item_json(it: RawItem) -> dict:
    """An item as events.items_json holds it (eventstore.save_events)."""
    return it.model_dump(mode="json", include={"source", "layer", "url", "title", "author", "published_at", "metrics"})


def _ticker_items(store, board: str, since: datetime, until: datetime | None = None) -> dict[str, list[RawItem]]:
    """ticker → the board's stored items published in [since, until), oldest first, quotes as stored now."""
    out: dict[str, list[RawItem]] = defaultdict(list)
    for r in store.conn.execute("SELECT * FROM raw_items WHERE published_at >= ? AND published_at < ? ORDER BY published_at",
                                (_utc(since), _utc(until) if until else "9999")):
        if f'"board": "{board}"' not in (r["metrics"] or ""):
            continue
        m = json.loads(r["metrics"])
        if m.get("board") == board and m.get("entity"):
            out[m["entity"]].append(upgrade(RawItem(
                source=r["source"], layer=r["layer"], external_id=r["external_id"], url=r["url"], title=r["title"],
                text=r["text"] or "", author=r["author"], published_at=datetime.fromisoformat(r["published_at"]),
                fetched_at=datetime.fromisoformat(r["fetched_at"]), metrics=m)))
    return out


def _backlog(store, items: list[RawItem], lens: MarketLens) -> list[RawItem]:
    """cluster_market's `context` for a run: the items of the window's tickers from before it, back to the start
    of the UTC day of the earliest announcement a quote of the window can follow."""
    start = min(aware(i.published_at) for i in items)
    reach = timedelta(hours=lens.attach_hours + (48 if lens.attach_skip_weekend else 0))
    since = (start - reach).astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    tickers = {(i.metrics or {}).get("entity") for i in items} - {None, ""}
    older = _ticker_items(store, lens.board, since, start)
    return [it for ent in tickers for it in older.get(ent, [])]


def _restate(store, lens: MarketLens, row_id: str, items: list[dict], as_of: datetime, min_score: float = 60.0) -> bool:
    """Give a stored event the items it holds now and score it as a run would have at `as_of`: the lens's rule
    score, the verdict it has if that is still its own (verdict_fresh), the ceilings. The verdict itself is kept.
    True if the score moved."""
    with store.conn:
        store.conn.execute("UPDATE events SET items_json=? WHERE id=?", (json.dumps(items, ensure_ascii=False), row_id))
    row = store.conn.execute(_STORED + " WHERE id=?", (row_id,)).fetchone()
    full = _stored_full(store, row, lens)
    shape = build_event(row["canonical_key"], full.items)
    bd = lens.score(shape, as_of)
    old = json.loads(row["llm_json"]) if row["llm_json"] else None
    ceiling = lens.ceiling(shape)
    if old is not None and old.get("opportunity_score") is not None and verdict_fresh(old, shape, lens):
        blend(bd, old, lens)
    elif bd.total >= min_score and (ceiling is None or ceiling >= float(os.environ.get("FS_LLM_MARKET_FLOOR", "35"))):
        bd.penalties["unjudged"] = round(min_score - 1 - bd.total, 1)
        bd.total = min_score - 1
        bd.reasons.append("待 LLM 研判：规则分已过线，研判前不推送")
    cap_halt(bd, shape, lens)
    cap_move(bd, shape, lens)
    with store.conn:
        store.conn.execute(
            "UPDATE events SET items_json=?, title=?, first_seen=?, first_source=?, layer_first_seen_json=?, score=?,"
            " barrier_type=?, breakdown_json=?, updated_at=? WHERE id=?",
            (json.dumps([_item_json(it) for it in shape.items], ensure_ascii=False),
             sorted(shape.items, key=_authority_first(lens))[0].title, _utc(shape.first_seen), shape.first_source,
             json.dumps({k: _utc(v) for k, v in shape.layer_first_seen.items()}), bd.total, bd.barrier_type,
             bd.model_dump_json(), _utc(as_of), row_id))
    return abs(bd.total - row["score"]) >= 0.05


def attach_stored(store, lens: MarketLens, now: datetime, days: int = 30) -> dict[str, Any]:
    """Stored cards that hold nothing but one day's quotes, as cluster_market builds them since 2026-12-21:
      restored  the ticker has company items on the quote's own day: the card lost them when they left the scan
                window before the quote did. It gets them back, under its own id.
      attached  the quote follows an announcement (quote_days): it goes into the announcement's card, which is
                scored again with it (confirmation, heat, the quote's time) and keeps its id and its verdict; the
                quote's own card is hidden under it (merged_into), as stories.py and eventstore.mark_merged hide
                a card whose posts live in another. Nothing is deleted.
      no_card   the announcement's own day has no stored card (keyed by its scan window's first day before
                2026-12-20, and gone from the window since): the quote stays a card, under its ceiling.
    Cards that hold anything else, or quotes of several days, are not touched: nothing is taken out of a card
    here. Scores are as of the cards' last run; a second pass changes nothing."""
    rows = store.conn.execute(
        _STORED + " WHERE board=? AND merged_into IS NULL AND canonical_key LIKE 'mk:%' AND first_seen>=?"
        " ORDER BY first_seen", (lens.board, (now - timedelta(days=days)).isoformat())).fetchall()
    stats: dict[str, Any] = {"restored": 0, "attached": 0, "hidden": 0, "no_card": 0, "rescored": 0, "pairs": []}
    lone = [r for r in rows if (held := json.loads(r["items_json"])) and all(
        i.get("source") in lens.move_sources and (i.get("metrics") or {}).get("change_pct") is not None for i in held)]
    if not lone or not lens.attach_hours:
        return stats
    pool = _ticker_items(store, lens.board, datetime.fromisoformat(lone[0]["first_seen"]) - timedelta(days=7))
    for row in lone:
        ent, day = row["canonical_key"][3:-9], row["canonical_key"][-8:]
        its = pool.get(ent, [])
        days_ = quote_days(its, lens)
        ids = item_ids(its)
        held = item_ids(json.loads(row["items_json"]))
        if not set(held) <= set(ids) or any(_day(its[ids.index(i)]) != day for i in held):
            continue  # a quote that is not in raw_items any more, or of another day than the card's
        homes = {days_[ids.index(i)] for i in held}
        if homes == {day}:
            mine = [it for it, d in zip(its, days_) if d == day]
            if len(mine) > len(held):
                stats["rescored"] += _restate(store, lens, row["id"], [_item_json(it) for it in mine],
                                              datetime.fromisoformat(row["updated_at"]))
                stats["restored"] += 1
            continue
        if len(homes) != 1:
            continue
        target = store.conn.execute(_STORED + " WHERE board=? AND canonical_key=?",
                                    (lens.board, f"mk:{ent}:{next(iter(homes))}")).fetchone()
        if target is None:
            stats["no_card"] += 1
            continue
        there = json.loads(target["items_json"])
        have = set(item_ids(there))
        more = [it for it, i, d in zip(its, ids, days_) if d in homes and i not in have]  # its day's items, and the quote
        if more:  # else the card holds the quote already (from the window keyed by its first day): only the copy goes
            stats["rescored"] += _restate(
                store, lens, target["id"], there + [_item_json(it) for it in more],
                max(datetime.fromisoformat(target["updated_at"]), datetime.fromisoformat(row["updated_at"])))
        with store.conn:
            store.conn.execute("UPDATE events SET merged_into=? WHERE id=?", (target["id"], row["id"]))
        stats["attached"] += len(held)
        stats["hidden"] += 1
        stats["pairs"].append((row["id"], target["id"]))
    return stats


def own_quotes(store, lens: MarketLens, events: list[Event], now: datetime, days: int = 10) -> int:
    """After a run saved its events: a quote it placed is in no other card. A card saved by an earlier run that
    holds it (the quote's own card from before its announcement came in, or from before 2026-12-21; the
    announcement's card the quote has left for a filing on its own day) loses it and is scored again as of its
    last run; one that held nothing else is hidden under the card that holds the quote now (merged_into)."""
    owner = {i: ev.id for ev in events for it, i in zip(ev.items, item_ids(ev.items)) if lens.is_quote(it)}
    if not owner:
        return 0
    built, moved = {ev.id for ev in events}, 0
    for row in store.conn.execute(
            "SELECT id, items_json, updated_at FROM events WHERE board=? AND merged_into IS NULL AND canonical_key LIKE 'mk:%'"
            " AND first_seen>=?", (lens.board, (now - timedelta(days=days)).isoformat())).fetchall():
        if row["id"] in built:
            continue
        held = json.loads(row["items_json"])
        gone = [i for it, i in zip(held, item_ids(held)) if i in owner and it.get("source") in lens.move_sources]
        if not gone:
            continue
        keep = [it for it, i in zip(held, item_ids(held)) if i not in gone]
        if keep:
            _restate(store, lens, row["id"], keep, datetime.fromisoformat(row["updated_at"]))
        else:
            with store.conn:
                store.conn.execute("UPDATE events SET merged_into=? WHERE id=?", (owner[gone[-1]], row["id"]))
        moved += 1
    return moved


def rejudge_stored(store, board: str, now: datetime | None = None, days: int = 30, limit: int = 100000,
                   min_score: float = 60.0, use_llm: bool = True) -> dict[str, int]:
    """Bring the stored events of `board` first seen in the last `days` up to the current lens and prompt (after a
    scoring change; pipeline.rejudge_outdated does tech). Judged events whose verdict is from an older version are
    judged again: rule part (from their last run, kept) + the new verdict through blend(). Unjudged events get
    the current lens's rule score as of their last run if the lens change moved it, and are judged when the score
    they had when first seen reaches the run's judge floor (FS_LLM_MARKET_FLOOR), as a run would; else capped below
    `min_score`. Unjudged events the change did not touch are left to the runs.
    A failed call leaves the event as it is.

    Halt notices the lens no longer gives the category's full weight (2026-12-21: a lone notice without a cause, a
    technical halt) are settled without the model first — the current rule score as of their last run, the verdict
    they have, the ceiling (cap_halt) — and counted in rule_updated. Then only the judged lone notices without a
    cause go to the judge (the old prompt put any halt at 70+); technical halts never do, nor do halts nobody
    judged. Every other halt keeps its score and verdict. `use_llm=False` stops after the settling: `due` is then
    the number of calls a full run would make.

    Events that hold a quote and nothing that says why the price moved (stocks.yaml `moves`) are settled the same
    way: the rule part of their last run as it is, the verdict they have if it is still theirs, the ceiling of their
    band (cap_move). A verdict written for other items than the event holds (_items_fresh, _move_fresh: a headline
    about a halt or a filing on an event that holds only a quote) is marked `_stale`, taken out of the score and
    judged again, whatever the band; so are the cards that hold a technical halt notice and a quote, judged by the
    prompt that put any halt at 70+. Events with a quote and a filing, an announcement or a stated halt keep
    their score and verdict."""
    from .pipeline import _stored_event  # local import: pipeline imports this module

    now = now or datetime.now(timezone.utc)
    lens = MarketLens.load(board)
    floor = float(os.environ.get("FS_LLM_MARKET_FLOOR", "35"))
    select = (_STORED + " WHERE board=? AND merged_into IS NULL AND first_seen>=? ORDER BY score DESC",
              (board, (now - timedelta(days=days)).isoformat()))
    rows = store.conn.execute(*select).fetchall()
    if lens.move_sources:
        # 1. verdicts written for other items than their event holds, before anything is put back: a card that held
        #    a halt notice and now holds a quote shows the halt's headline, and stays due once its notice is back
        marked = 0
        for row in rows:
            old = json.loads(row["llm_json"]) if row["llm_json"] else None
            held = json.loads(row["items_json"])
            if old is None or "_stale" in old or not any(i.get("source") in lens.move_sources for i in held):
                continue
            light = build_event(row["canonical_key"], [RawItem(
                source=i.get("source") or "", layer=i.get("layer") or "fact", external_id="", url=i.get("url") or "",
                title=i.get("title") or "", published_at=datetime.fromisoformat(str(i["published_at"]).replace("Z", "+00:00")),
                metrics=i.get("metrics") if isinstance(i.get("metrics"), dict) else {}) for i in held])
            why = None
            if board in ITEM_BOARDS and not _items_fresh(old, item_ids(held)):
                why = "items it was written on have left the event"
            elif not _move_fresh(old, lens.move_stamp(light), lens.move_category):
                why = f"about {old.get('category') or '?'}, on an event that holds a quote and nothing that says why"
            if why:
                with store.conn:
                    store.conn.execute("UPDATE events SET llm_json=? WHERE id=?", (json.dumps(
                        {**old, "_stale": f"{now:%Y-%m-%d}: {why}"}, ensure_ascii=False), row["id"]))
                marked += 1
        # 2. quotes go where cluster_market puts them now: a card gets back the items of its day, a quote joins the
        #    announcement it follows and its own card is hidden
        moved = attach_stored(store, lens, now, days)
        log.info("rejudge %s: %d verdicts written for other items than their event holds; quote-only cards: %d got the"
                 " items of their day back, %d hidden under the announcement's card (%d quotes), %d whose announcement"
                 " has no card", board, marked, moved["restored"], moved["hidden"], moved["attached"], moved["no_card"])
        rows = store.conn.execute(*select).fetchall()
    todo, stats = [], {"due": 0, "done": 0, "failed": 0, "rule_updated": moved["rescored"] if lens.move_sources else 0}
    halts = {"seen": 0, "moved": 0, "due": 0}  # halt notices the lens gives less than the category's weight (logged)
    moves = {"seen": 0, "moved": 0, "due": 0}  # events with a quote and nothing that says why (logged)
    for row in rows:
        old = json.loads(row["llm_json"]) if row["llm_json"] else None
        stamp = move = None
        held = json.loads(row["items_json"])
        other = old is not None and "_stale" in old  # written for other items than the event holds (marked above)
        if (lens.halt_category and any((i.get("metrics") or {}).get("category_hint") == lens.halt_category for i in held)) \
                or any(i.get("source") in lens.move_sources for i in held) or other:
            try:
                full = _stored_full(store, row, lens)
            except Exception as e:  # one odd row must not stop the rest
                log.warning("rejudge %s: cannot rebuild (%s: %s)", row["id"], type(e).__name__, str(e)[:120])
                continue
            stamp, move = lens.halt_stamp(full), lens.move_stamp(full)
            # a card with a quote whose verdict is not its own as it stands now (it got its day's items back, or a
            # quote, and holds more than the verdict was written on): judged again, as a run would
            other = other or (move is not None and old is not None and not verdict_fresh(old, full, lens))
        # the notice lost points, or a quote stands with nothing that says why: every other event is as it was
        if stamp in ("undisclosed", "routine", "routine+") or move == "lone" or other:
            stored = ScoreBreakdown.model_validate_json(row["breakdown_json"])
            stale = old is not None and (old.get("_v") != verdict_version(board) or not _halt_fresh(old, stamp) or other)
            if stamp in ("undisclosed", "routine", "routine+"):
                bd = lens.score(full, datetime.fromisoformat(row["updated_at"]))
            else:  # the lens gives a quote what it gave it: the rule part of its last run, kept
                bd = _rule_part(stored)
                if stale:
                    bd.barrier_type = lens.category(full)
            settled = bd.model_copy(deep=True)
            ceiling = lens.ceiling(full)
            if old is not None and "llm" in stored.components and not stale:  # as a run: a verdict that still holds
                blend(settled, old, lens)
            elif settled.total >= min_score and (ceiling is None or ceiling >= floor):  # as a run: nothing above the line on rules alone
                settled.penalties["unjudged"] = round(min_score - 1 - settled.total, 1)
                settled.total = min_score - 1
                settled.reasons.append("待 LLM 研判：规则分已过线，研判前不推送")
            cap_halt(settled, full, lens)
            cap_move(settled, full, lens)
            seen = halts if stamp in ("undisclosed", "routine", "routine+") else moves
            seen["seen"] += 1
            if abs(settled.total - row["score"]) >= 0.05:
                _save_scored(store, row, settled, None)
                stats["rule_updated"] += 1
                seen["moved"] += 1
            # judged again: what the verdict no longer covers. Never a technical halt whose verdict is its own (the
            # ceiling decides), always a verdict written for other items
            if stale and (stamp != "routine" or other):
                todo.append((row, full, bd))
                seen["due"] += 1
                if len(todo) >= limit:
                    break
            continue
        if old is not None and old.get("_v") == verdict_version(board):
            continue
        try:
            # a halt with a cause or company, a quote: every item, so that the judge's note and the ceiling see the cluster
            ev = full if stamp or move else _stored_event(store, row, head=6)[0]
        except Exception as e:  # one odd row must not stop the rest
            log.warning("rejudge %s: cannot rebuild (%s: %s)", row["id"], type(e).__name__, str(e)[:120])
            continue
        stored = ScoreBreakdown.model_validate_json(row["breakdown_json"])
        if old is None:  # never judged: the current lens's rule score, as of the event's last run …
            full = _stored_event(store, row, head=10 ** 6)[0]
            bd = lens.score(full, datetime.fromisoformat(row["updated_at"]))
            if abs(bd.total - row["score"]) < 0.05 or "unjudged" in stored.penalties:
                continue  # the lens change did not touch it (or it is queued for judging anyway): leave it to runs
            # … judged if the run that first saw it would have (its freshness has run down since)
            if lens.score(full, datetime.fromisoformat(row["first_seen"])).total < floor:
                if bd.total >= min_score:  # as a run: nothing above the line on rules alone
                    bd.penalties["unjudged"] = round(min_score - 1 - bd.total, 1)
                    bd.total = min_score - 1
                _save_scored(store, row, bd, None)
                stats["rule_updated"] += 1
                continue
        else:
            bd = stored.model_copy(update={
                "total": rule_score_of(stored),
                "components": {k: v for k, v in stored.components.items() if k not in ("llm", "rule")},
                "penalties": {k: v for k, v in stored.penalties.items() if k != "unjudged"},
                "reasons": [r for r in stored.reasons if not r.startswith(("LLM 研判", "待 LLM 研判"))]})
        todo.append((row, ev, bd))
        if len(todo) >= limit:
            break
    stats["due"] = len(todo)
    if halts["seen"]:
        log.info("rejudge %s: %d halt notices without a cause or technical, %d rescored without the model, %d of the"
                 " %d events due for the judge", board, halts["seen"], halts["moved"], halts["due"], len(todo))
    if moves["seen"]:
        log.info("rejudge %s: %d events with a quote and nothing that says why, %d rescored without the model, %d of"
                 " the %d events due for the judge", board, moves["seen"], moves["moved"], moves["due"], len(todo))
    if not use_llm:
        return stats
    for (row, ev, bd), new in zip(todo, llm.pmap(lambda t: judge(t[1], t[2].model_copy(deep=True), lens), todo)):
        if not new or new.get("opportunity_score") is None:
            stats["failed"] += 1
            continue
        stamp_verdict(new, ev, lens, json.loads(row["items_json"]))
        new.update(_rejudged=now.isoformat(), _score_before=row["score"])
        blend(bd, new, lens)
        cap_halt(bd, ev, lens)
        cap_move(bd, ev, lens)
        _save_scored(store, row, bd, new)
        stats["done"] += 1
    return stats


def reblend_stored(store, board: str = "cn", now: datetime | None = None, days: int = 30) -> dict[str, int]:
    """Recompute, without any model call, the score of every stored `board` event judged by the current prompt:
    cn_rubric() on the facts the verdict holds, then the same blend as a run. For changes to the cn rubric only."""
    if board != "cn":
        raise ValueError("only cn scores from stored facts")
    now = now or datetime.now(timezone.utc)
    lens = MarketLens.load(board)
    rows = store.conn.execute(
        "SELECT id, score, breakdown_json, llm_json FROM events WHERE board=? AND merged_into IS NULL AND first_seen>=?"
        " AND llm_json IS NOT NULL", (board, (now - timedelta(days=days)).isoformat())).fetchall()
    stats = {"seen": len(rows), "done": 0, "changed": 0}
    for row in rows:
        v = json.loads(row["llm_json"]) or {}
        if v.get("_v") != verdict_version(board) or not isinstance(v.get("checks"), dict):
            continue
        if (rub := cn_rubric(v["checks"])) is None:
            continue
        v["opportunity_score"], v["score_parts"] = rub
        stored = ScoreBreakdown.model_validate_json(row["breakdown_json"])
        bd = stored.model_copy(update={
            "total": rule_score_of(stored),
            "components": {k: val for k, val in stored.components.items() if k not in ("llm", "rule")},
            "penalties": {k: val for k, val in stored.penalties.items() if k != "unjudged"},
            "reasons": [r for r in stored.reasons if not r.startswith(("LLM 研判", "待 LLM 研判")) and r != CN_RISK_TAG]})
        blend(bd, v, lens)
        _save_scored(store, row, bd, v)
        stats["done"] += 1
        stats["changed"] += bd.total != row["score"]
    return stats


def _fresh(cached: dict, n: int, board: str = "", halt: str | None = None) -> bool:
    n0 = int(cached.get("_n_items") or 0)
    return (cached.get("_v") == verdict_version(board) and (n == n0 or (n0 and n0 <= n < max(n0 * 1.5, n0 + 3)))
            and _halt_fresh(cached, halt))


def make_card(ev: Event, bd: ScoreBreakdown, extra: dict | None, now: datetime) -> Card:
    x = extra or {}
    head = x.get("headline_zh") or ev.title
    src = "、".join(sorted({it.source for it in ev.items}))
    lines = [f"FirstSignal · {BOARDS[ev.board]}", "", f"# {head}", "",
             f"**{bd.total:.0f} 分** · {bd.barrier_type} · {x.get('claim_status') or '—'} · 信源 {src}", ""]
    if x.get("one_liner_zh"):
        lines += [x["one_liner_zh"], ""]
    for label, key in (("发生了什么", "what_happened_zh"), ("为什么值得注意", "why_matters_zh"),
                       ("相关标的", "affected_zh"), ("风险", "risk_zh")):
        if x.get(key):
            lines.append(f"- **{label}**：{x[key]}")
    if x.get("watch_points_zh"):
        lines.append("- **后续节点**：" + "；".join(x["watch_points_zh"]))
    lines += ["", "原文：" + " | ".join(it.url for it in ev.items[:3]), "", f"> {DISCLAIMER}"]
    return Card(event_id=ev.id, lens=ev.board, score=bd.total, breakdown=bd, markdown="\n".join(lines) + "\n",
                created_at=now, review_due=now + timedelta(days=7))


def run_boards(items: list[RawItem], store, es, now: datetime, cfg, dry_run: bool, sinks: list,
               use_llm: bool) -> tuple[dict[str, Any], list[tuple[Event, ScoreBreakdown]], dict[str, dict]]:
    """Score + judge + emit for every market board. Returns (stats per board, all scored, extras)."""
    from .pipeline import already_sent  # local import: pipeline imports this module
    from .stories import Stories

    stats: dict[str, Any] = {}
    all_scored: list[tuple[Event, ScoreBreakdown]] = []
    extras: dict[str, dict] = {}
    top_n = int(os.environ.get("FS_LLM_TRIAGE_MARKETS", "8"))
    floor = float(os.environ.get("FS_LLM_MARKET_FLOOR", "35"))
    story_on = es is not None and os.environ.get("FS_STORY_MERGE", "1") != "0"
    for board in MARKET_BOARDS:
        board_items = [i for i in items if board_of(i) == board]
        if not board_items:
            continue
        lens = MarketLens.load(board)
        if lens.move_sources:  # quotes stored before 2026-12-21: amounts with their unit, for the judge and the bands
            board_items = [upgrade(i) for i in board_items]
        # where a quote of the window belongs, and what its event holds, can lie before the window (cluster_market)
        events = cluster_market(board_items, lens, _backlog(store, board_items, lens) if lens.attach_hours else ())
        scored = [(ev, lens.score(ev, now)) for ev in events]
        scored.sort(key=lambda p: p[1].total, reverse=True)
        # events the story merge folded into another card (stories.py): saved as usual, hidden again right after
        released = Stories(store.conn).release_grown(board, events) if story_on and not dry_run else 0
        members = set(Stories(store.conn).links(board)) if story_on else set()
        todo: list[tuple[Event, ScoreBreakdown]] = []
        # the judge's budget goes by what an event can reach: a quote with nothing that says why scores 62 by rule
        # and is held at 49 or 20 whatever the verdict (lens.ceiling), and took the calls of the filings below it
        ceiling = {ev.id: lens.ceiling(ev) for ev, _ in scored}
        reach = lambda p: p[1].total if ceiling[p[0].id] is None else min(p[1].total, ceiling[p[0].id])  # noqa: E731
        for ev, bd in sorted(scored, key=reach, reverse=True):
            cached = es.get_llm(ev.id) if es is not None else None
            if cached and verdict_fresh(cached, ev, lens):
                extras[ev.id] = cached
            elif ev.canonical_key in members:
                continue
            elif use_llm and not dry_run and reach((ev, bd)) >= floor and len(todo) < top_n:
                todo.append((ev, bd))
        calls = len(todo)
        # Model calls in parallel (FS_LLM_CONCURRENCY); the store is only touched from this thread.
        for (ev, _), x in zip(todo, llm.pmap(lambda eb: judge(eb[0], eb[1], lens), todo)):
            if x:
                extras[ev.id] = stamp_verdict(x, ev, lens)
        # cn: not in the feed either (candidate_score) — a hot list's rule score says nothing about who pays
        line = cfg.thresholds.candidate_score if board == "cn" else cfg.thresholds.min_score
        for ev, bd in scored:
            if ev.id in extras:
                blend(bd, extras[ev.id], lens)
            elif use_llm and bd.total >= line and (ceiling[ev.id] is None or ceiling[ev.id] >= floor):
                # Nothing is pushed on rules alone: cap until the model has judged it (queued for next runs).
                bd.penalties["unjudged"] = round(line - 1 - bd.total, 1)
                bd.total = line - 1
                bd.reasons.append("待 LLM 研判：规则分已过线，研判前不推送")
            cap_halt(bd, ev, lens)
            cap_move(bd, ev, lens)
        scored.sort(key=lambda p: p[1].total, reverse=True)
        emitted = 0
        if es is not None:
            es.save_events(scored, lens.name, now)
            for ev, _ in scored:
                if ev.id in extras:
                    es.set_llm(ev.id, extras[ev.id])
            if lens.attach_hours:  # a quote that joined its announcement's card, or left it, is in no other card
                try:
                    own_quotes(store, lens, events, now)
                except Exception as e:  # never break the run
                    log.warning("quotes %s: %s: %s", board, type(e).__name__, e)
        story: dict[str, Any] = {}
        if story_on:
            # the same story told by several hot lists / sources, or one ticker's event split across days; a dry
            # run asks nothing but still re-applies the links its save cleared
            t0 = datetime.now().timestamp()
            try:
                story = Stories(store.conn).run(now, board=board, judge=use_llm and not dry_run)
            except Exception as e:  # never break the run
                log.warning("story merge %s: %s: %s", board, type(e).__name__, e)
            story.update(seconds=round(datetime.now().timestamp() - t0, 1), released=released)
            members = set(Stories(store.conn).links(board))
        above = [(e, b) for e, b in scored if b.total >= cfg.thresholds.min_score and e.canonical_key not in members]
        for ev, bd in above[: cfg.thresholds.max_cards]:
            if dry_run or already_sent(store, ev.id, board):
                continue
            card = make_card(ev, bd, extras.get(ev.id), now)
            for sink in sinks:
                try:
                    sink.send(card, f"[{BOARDS[board]}] {(extras.get(ev.id) or {}).get('headline_zh') or ev.title}")
                except Exception as e:
                    log.warning("sink %s: failed (%s)", sink.name, e)
            store.save_card(card)
            emitted += 1
        stats[board] = {"items": len(board_items), "events": len(events), "llm_calls": calls,
                        "above_min": len(above), "emitted": emitted, "story_merge": story}
        all_scored += scored
    return stats, all_scored, extras
