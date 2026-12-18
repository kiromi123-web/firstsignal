"""Stocks + crypto boards: entity clustering, rule scoring, LLM triage and cards.

These boards answer "what just happened that matters, and is it still early?" — event intel only.
No buy/sell/target-price/position advice is ever generated (securities-advice licensing; crypto is
self-use only because mainland China bans crypto business activities).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from . import llm
from .cluster import build_event, cluster
from .lens import DEFAULT_LENS
from .models import Card, Event, RawItem, ScoreBreakdown
from .sources._http import aware

log = logging.getLogger("firstsignal.markets")

BOARDS = {"tech": "科技应用", "cn": "国内热点", "stocks": "股票", "crypto": "加密货币"}
MARKET_BOARDS = ("stocks", "crypto", "cn")
LENS_DIR = DEFAULT_LENS.parent
MARKET_VERSION = 2  # 2: plain-language headlines
BOARD_VERSIONS = {"cn": 3}  # per-board prompt version (cn 3: banded prompt); other boards use MARKET_VERSION


def verdict_version(board: str) -> int:
    return BOARD_VERSIONS.get(board, MARKET_VERSION)
DISCLAIMER = "仅为公开信息整理，不构成任何投资建议。"
OPINION_SOURCES = {"polymarket"}  # what people bet will happen — a signal, never a fact or a second confirmation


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

    @classmethod
    def load(cls, board: str) -> "MarketLens":
        return cls(yaml.safe_load((LENS_DIR / f"{board}.yaml").read_text(encoding="utf-8")))

    def category(self, ev: Event) -> str:
        hints = [it.metrics.get("category_hint") for it in ev.items if it.metrics.get("category_hint")]
        best = max(hints, key=lambda h: self.categories.get(h, 0), default=None)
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
        comp["category"] = min(35.0, self.categories.get(cat, 0.0))
        reasons.append(f"事件类型：{cat}（+{comp['category']:.0f}）")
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
        text = " ".join(it.title for it in ev.items).lower()
        if any(r in text for r in self.routine):
            pen["routine"] = -15.0
            reasons.append("例行/软文（-15）")
        total = max(0.0, min(100.0, sum(comp.values()) + sum(pen.values())))
        return ScoreBreakdown(components=comp, penalties=pen, total=round(total, 1), reasons=reasons,
                              barrier_type=cat)


def _authority_first(lens: MarketLens):
    return lambda it: (-lens.authority.get(it.source, 8.0), aware(it.published_at))


def cluster_market(items: list[RawItem], lens: MarketLens) -> list[Event]:
    """Same entity (ticker / coin) within the window → one event; everything else by URL/title."""
    by_entity: dict[str, list[RawItem]] = defaultdict(list)
    rest: list[RawItem] = []
    for it in items:
        ent = (it.metrics or {}).get("entity")
        (by_entity[ent].append(it) if ent else rest.append(it))
    events: list[Event] = []
    for ent, its in by_entity.items():
        first = min(aware(i.published_at) for i in its)
        ev = build_event(f"mk:{ent}:{first:%Y%m%d}", its)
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
        "知名公司的业绩大幅偏离、重大并购、监管处罚、停牌待公布重大消息、破产 ≥70。\n"
        "严格合规：只陈述事实和可验证的后续节点，绝不给出买入、卖出、持有、目标价、仓位、涨跌预测等投资建议。\n"
    ),
    "crypto": (
        "你是加密货币市场事件情报分析员，服务中文读者。任务：判断事件的信息价值，并用中文讲清楚。\n"
        "opportunity_score（0–100）= 信息价值 = 重要性 × 时效 × 信息差。币安/Coinbase/Upbit 新上币、大额安全事件、"
        "监管动作、头部协议资金大幅异动 高；小币热搜、软文、价格预测 低。识别诈骗、拉盘出货、假公告，写进 risk_zh。\n"
        "严格合规：不给出买卖、杠杆、仓位、价格预测建议，不提供规避监管或出入金的方法；"
        "risk_zh 最后一句注明中国大陆禁止虚拟货币相关业务活动。\n"
    ),
}
OUTPUT_SPEC = (
    "读者是普通用户：所有中文字段用大白话；专业术语（8-K、TVL、停牌代码、ST、可转债等）要换成白话或加一句解释；"
    "不知名的公司/币种要说明它是做什么的（如「美国生物药公司 XX（代码）」）。\n"
    "只输出 JSON：{{\"headline_zh\": \"≤28 字，含公司/币种名与代码，说清发生了什么\", \"one_liner_zh\": \"≤60 字\", "
    "\"opportunity_score\": 0-100 整数, \"category\": \"从 [{cats}] 中选一个\", \"what_happened_zh\": \"发生了什么\", "
    "\"why_matters_zh\": \"为什么值得注意\", \"watch_points_zh\": [\"2-3 条后续可验证的事实节点\"], "
    "\"affected_zh\": \"相关公司/币种/板块\", \"risk_zh\": \"信息本身的不确定性与风险\", "
    "\"claim_status\": \"官方公告 / 媒体报道 / 传闻\"}}"
)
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
    system = SYSTEMS[lens.board] + OUTPUT_SPEC.format(cats="/".join(lens.categories))
    try:
        raw = llm._call(_prompt(ev, bd), client, system=system, max_tokens=1500)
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
    wp = data.get("watch_points_zh") or []
    data["watch_points_zh"] = [wp] if isinstance(wp, str) else [str(x) for x in wp][:4]
    # Belt and braces: strip any sentence that slipped into advice territory.
    for k in ("one_liner_zh", "why_matters_zh", "what_happened_zh"):
        if isinstance(data.get(k), str) and _ADVICE.search(data[k]):
            data[k] = "；".join(s for s in re.split(r"[；。]", data[k]) if s and not _ADVICE.search(s))
    data["board"] = ev.board
    return data


def blend(bd: ScoreBreakdown, extra: dict | None, lens: MarketLens, weight: float = 0.6) -> None:
    if not extra or extra.get("opportunity_score") is None:
        return
    rule, s = bd.total, extra["opportunity_score"]
    bd.total = round((1 - weight) * rule + weight * s, 1)
    bd.components["llm"] = float(s)
    bd.reasons.insert(0, f"LLM 研判：{s} 分（规则 {rule:.0f} × {1 - weight:.1f} + LLM × {weight:.1f}）"
                         f" — {extra.get('one_liner_zh', '')}")
    if extra.get("category") in lens.categories:
        bd.barrier_type = extra["category"]


def _fresh(cached: dict, n: int, board: str = "") -> bool:
    n0 = int(cached.get("_n_items") or 0)
    return cached.get("_v") == verdict_version(board) and (n == n0 or (n0 and n0 <= n < max(n0 * 1.5, n0 + 3)))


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

    stats: dict[str, Any] = {}
    all_scored: list[tuple[Event, ScoreBreakdown]] = []
    extras: dict[str, dict] = {}
    top_n = int(os.environ.get("FS_LLM_TRIAGE_MARKETS", "8"))
    floor = float(os.environ.get("FS_LLM_MARKET_FLOOR", "35"))
    for board in MARKET_BOARDS:
        board_items = [i for i in items if board_of(i) == board]
        if not board_items:
            continue
        lens = MarketLens.load(board)
        events = cluster_market(board_items, lens)
        scored = [(ev, lens.score(ev, now)) for ev in events]
        scored.sort(key=lambda p: p[1].total, reverse=True)
        todo: list[tuple[Event, ScoreBreakdown]] = []
        for ev, bd in scored:
            cached = es.get_llm(ev.id) if es is not None else None
            if cached and _fresh(cached, len(ev.items), board):
                extras[ev.id] = cached
            elif use_llm and not dry_run and bd.total >= floor and len(todo) < top_n:
                todo.append((ev, bd))
        calls = len(todo)
        # Model calls in parallel (FS_LLM_CONCURRENCY); the store is only touched from this thread.
        for (ev, _), x in zip(todo, llm.pmap(lambda eb: judge(eb[0], eb[1], lens), todo)):
            if x:
                x.update(_n_items=len(ev.items), _v=verdict_version(board))
                extras[ev.id] = x
        for ev, bd in scored:
            if ev.id in extras:
                blend(bd, extras[ev.id], lens)
            elif use_llm and bd.total >= cfg.thresholds.min_score:
                # Nothing is pushed on rules alone: cap until the model has judged it (queued for next runs).
                bd.penalties["unjudged"] = round(cfg.thresholds.min_score - 1 - bd.total, 1)
                bd.total = cfg.thresholds.min_score - 1
                bd.reasons.append("待 LLM 研判：规则分已过线，研判前不推送")
        scored.sort(key=lambda p: p[1].total, reverse=True)
        emitted = 0
        if es is not None:
            es.save_events(scored, lens.name, now)
            for ev, _ in scored:
                if ev.id in extras:
                    es.set_llm(ev.id, extras[ev.id])
        above = [(e, b) for e, b in scored if b.total >= cfg.thresholds.min_score]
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
                        "above_min": len(above), "emitted": emitted}
        all_scored += scored
    return stats, all_scored, extras
