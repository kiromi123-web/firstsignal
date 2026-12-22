"""Render intel cards (Chinese markdown) following 04-intel-card-template."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .models import Card, Event, ScoreBreakdown
from .sources._http import aware, has_cjk

BJT = timezone(timedelta(hours=8), "Asia/Shanghai")
REVIEW_DAYS = 30
PENDING = "待 LLM 补充"
LAYER_ZH = {"fact": "事实层", "primary": "一手", "money": "收入层", "hype": "扩散", "diffusion": "扩散",
            "discussion": "讨论", "zh": "中文圈"}
COMP_ZH = {"freshness": "早（信息差）", "evidence": "证据强度", "velocity": "增速",
           "barrier": "门槛", "demand": "需求", "risk": "合规风险", "spread": "扩散广度",
           "llm": "LLM 研判", "rule": "规则分（只微调 ±6）"}
METRIC_ZH = {"points": "HN 分", "num_comments": "评论", "stars": "star", "forks": "fork",
             "stars_week": "一周涨星", "stars_today": "今日涨星", "stars_per_day": "涨星/天",
             "score": "赞", "likes": "赞", "retweets": "转发", "lines_changed": "变更行"}


def emoji(score: float) -> str:
    return "🟢" if score >= 80 else "🟡" if score >= 60 else "🔴"


def fmt_time(dt: datetime) -> str:
    dt = aware(dt)
    utc = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"{utc} / 北京时间 {dt.astimezone(BJT).strftime('%Y-%m-%d %H:%M')}"


def _timeline(event: Event) -> str:
    steps = sorted(event.layer_first_seen.items(), key=lambda kv: aware(kv[1]))
    parts = [f"{LAYER_ZH.get(layer, layer)} {aware(ts).astimezone(BJT):%m-%d %H:%M}" for layer, ts in steps]
    zh = [aware(it.published_at) for it in event.items if has_cjk(it.title + it.text)]
    parts.append(f"中文圈 {min(zh).astimezone(BJT):%m-%d %H:%M}" if zh else "中文圈 尚未出现")
    return " → ".join(parts)


def _lead(event: Event, now: datetime, zh_res: dict | None = None) -> str:
    if zh_res is not None:
        from .zh_check import describe
        return describe(zh_res, aware(event.first_seen))
    zh = [aware(it.published_at) for it in event.items if has_cjk(it.title + it.text)]
    if zh:
        return f"{(min(zh) - aware(event.first_seen)).total_seconds() / 86400:.1f} 天"
    return "中文扩散：未检测（仅确认已抓取的内容里没有中文）"


def _evidence(event: Event, limit: int = 6) -> list[str]:
    out = []
    for it in event.items[:limit]:
        ms = [f"{METRIC_ZH[k]} {v}" for k, v in it.metrics.items() if k in METRIC_ZH and v]
        hits = it.metrics.get("keyword_hits") or {}
        if hits:
            ms.append("关键词 " + "、".join(hits))
        tail = f"（{'，'.join(ms)}）" if ms else ""
        out.append(f"- [{it.source}·{LAYER_ZH.get(it.layer, it.layer)}] [{it.title}]({it.url}){tail}")
    return out


def render_markdown(event: Event, bd: ScoreBreakdown, llm: dict[str, Any] | None = None,
                    now: datetime | None = None) -> str:
    now = aware(now or datetime.now(timezone.utc))
    llm = llm or {}
    review = now + timedelta(days=REVIEW_DAYS)
    ideas = llm.get("bridge_ideas_zh") or []
    steps = [f"{i}. {ideas[i - 1] if len(ideas) >= i else PENDING}" for i in (1, 2, 3)]
    first = event.items[0] if event.items else None
    claim = llm.get("claim_status")
    claim_tag = {"已核实": "✅ 收入已核实", "自述未核实": "⚠️ 收入为作者自述，未核实"}.get(claim or "", "")
    xianyu = llm.get("xianyu_keywords_zh") or []
    lines = [
        f"{emoji(bd.total)} 情报卡 #{event.id}｜{bd.total:.0f} 分｜门槛类型：{bd.barrier_type}",
        "",
        f"## {llm.get('headline_zh') or event.title}",
        "",
        f"一句话：{llm.get('one_liner_zh') or PENDING}",
        *([f"可信度：{claim_tag}"] if claim_tag else []),
        f"原文：{event.title}",
        "",
        f"首发：{event.first_source} · {fmt_time(event.first_seen)}"
        + (f" · {first.url}" if first else ""),
        f"扩散：{_timeline(event)}",
        _lead(event, now, llm.get("zh_check") if "zh_check" in llm else None),
        "",
        "### 证据",
        *_evidence(event),
        "",
        "### 门槛",
        f"- 类型：{bd.barrier_type}",
        f"- 说明：{llm.get('barrier_desc_zh') or PENDING}",
        *[f"- 命中（{g}）：{'、'.join(v)}" for g, v in bd.hits.items()
          if v and g.endswith(("_barrier", "_change"))],
        "",
        "### 打分明细",
        "| 维度 | 得分 |",
        "|---|---|",
        *[f"| {COMP_ZH.get(k, k)} | {v:g} |" for k, v in bd.components.items()],
        *[f"| 扣分：{k} | {v:g} |" for k, v in bd.penalties.items()],
        f"| **合计** | **{bd.total:g}** |",
        "",
        *[f"- {r}" for r in bd.reasons],
        "",
        "### 下一步 3 件事 / 适配",
        *steps,
        "",
        f"主要风险：{llm.get('risk_zh') or PENDING}",
        *(["", "### 闲鱼人工抽检", f"- 搜索词：{'、'.join(xianyu)}",
           "- 记录：挂单数 / 最低价 / 最高价（在网页详情页填写；价格跌到 9.9 = 窗口在关）"] if xianyu else []),
        f"30 天复盘日：{review.astimezone(BJT):%Y-%m-%d} · 验证标准：{PENDING if not llm else '门槛是否仍存在、中文圈是否出现同类供给'}",
    ]
    return "\n".join(lines) + "\n"


def make_card(event: Event, bd: ScoreBreakdown, lens: str = "barrier_gap",
              llm: dict[str, Any] | None = None, now: datetime | None = None) -> Card:
    now = aware(now or datetime.now(timezone.utc))
    return Card(event_id=event.id, lens=lens, score=bd.total, breakdown=bd,
                markdown=render_markdown(event, bd, llm, now), created_at=now,
                review_due=now + timedelta(days=REVIEW_DAYS))
