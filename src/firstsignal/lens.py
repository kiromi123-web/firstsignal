"""Lens: YAML keyword groups + scorer producing a ScoreBreakdown."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .models import Event, ScoreBreakdown
from .sources._http import aware, has_cjk
from .sources.github import stars_per_day
from .topics import display, is_region_locked

DEFAULT_LENS = Path(__file__).resolve().parents[2] / "lenses" / "barrier_gap.yaml"
BARRIER_GROUPS = {"policy_change": "政策变化", "access_barrier": "访问门槛",
                  "payment_barrier": "支付门槛", "operation_barrier": "操作门槛"}
REGION_LOCK_PTS = 8  # new capability from a vendor that does not serve mainland China
COPY_GAP_PTS = 12  # "someone overseas is paid for X, nobody does it in Chinese yet"
TOPIC_SHARE_MIN_ITEMS = 20
TOPIC_PENALTY_SHARE = 0.05
CLONE_PTS = 4  # per open-source alternative of a topic: the barrier is real enough that people rebuild it
CLONE_MAX = 12
ZH_SPREAD = {"douyin_hot", "zhihu_hot", "v2ex", "bilibili_hot", "weibo_hot", "xiaohongshu", "baidu_hot",
             "toutiao_hot", "juejin_hot", "linuxdo"}  # mass-audience Chinese platforms (not translated news)
BARRIER_PTS = {"policy_change": 6, "access_barrier": 6, "payment_barrier": 5, "operation_barrier": 4}


def _pattern(kw: str) -> re.Pattern:
    if kw.startswith("re:"):  # raw regex entry, e.g. "re:\$\d+k"
        return re.compile(kw[3:])
    k = re.escape(kw.lower())
    pre = r"(?<![a-z0-9])" if kw[:1].isascii() and kw[:1].isalnum() else ""
    post = r"(?![a-z0-9])" if kw[-1:].isascii() and kw[-1:].isalnum() else ""
    return re.compile(pre + k + post)


class Lens:
    def __init__(self, spec: dict[str, Any]):
        self.name: str = spec.get("name", "lens")
        self.weights: dict[str, float] = spec.get("weights", {})
        self.no_signal_penalty: float = float(spec.get("penalties", {}).get("no_gap_signal", 0))
        self.groups = {g: [(k, _pattern(k)) for k in kws] for g, kws in spec.get("keywords", {}).items()}
        risk = spec.get("risk", {})
        self.flagged = [(k, _pattern(k)) for k in risk.get("flagged", [])]
        self.severe = [(k, _pattern(k)) for k in risk.get("severe", [])]

    @classmethod
    def load(cls, path: str | Path = DEFAULT_LENS) -> "Lens":
        return cls(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    @staticmethod
    def _match(text: str, pats: list[tuple[str, re.Pattern]]) -> list[str]:
        return [m.group(0).strip() if k.startswith("re:") else k for k, p in pats if (m := p.search(text))]

    @staticmethod
    def item_text(it) -> str:
        parts = [it.title, it.text] + list((it.metrics.get("keyword_hits") or {}).keys())
        return "\n".join(p for p in parts if p).lower()

    @classmethod
    def event_text(cls, event: Event) -> str:
        return "\n".join(t for it in event.items if (t := cls.item_text(it)))

    def _without_risky_posts(self, event: Event) -> tuple[Event, int]:
        """A topic is many independent posts: one "跑分"/"fraud" post must not drop the whole topic."""
        if not event.canonical_key.startswith("topic:"):
            return event, 0
        bad = [i for i, it in enumerate(event.items) if self._match(self.item_text(it), self.severe)]
        if not bad or len(bad) * 2 >= len(event.items):
            return event, 0
        keep = [it for i, it in enumerate(event.items) if i not in set(bad)]
        return event.model_copy(update={"items": keep}), len(bad)

    def hits(self, event: Event) -> dict[str, list[str]]:
        text = self.event_text(event)
        out = {g: self._match(text, pats) for g, pats in self.groups.items()}
        out["risk_flagged"] = self._match(text, self.flagged)
        out["risk_severe"] = self._match(text, self.severe)
        if event.canonical_key.startswith("topic:") and len(event.items) >= TOPIC_SHARE_MIN_ITEMS:
            # Big topics hit every keyword somewhere; a penalty needs a share of the posts behind it.
            texts = [self.item_text(it) for it in event.items]
            need = max(2, TOPIC_PENALTY_SHARE * len(texts))
            pats = dict(self.flagged + self.groups.get("late_signal", []))
            for g in ("risk_flagged", "late_signal"):
                out[g] = [k for k in out.get(g, []) if k.startswith("re:") or
                          sum(1 for t in texts if pats[k].search(t)) >= need]
        return out

    def classify(self, event: Event, hits: dict[str, list[str]] | None = None) -> str:
        hits = hits if hits is not None else self.hits(event)
        scores = {g: len(hits.get(g, [])) * BARRIER_PTS[g] for g in BARRIER_GROUPS}
        topic = event.canonical_key[6:] if event.canonical_key.startswith("topic:") else None
        if topic and is_region_locked(topic, event.meta):
            scores["access_barrier"] += REGION_LOCK_PTS
        if any(it.source == "policy_watch" for it in event.items):
            scores["policy_change"] += 8
        best = max(BARRIER_GROUPS, key=lambda g: scores[g])  # dict order breaks ties
        return BARRIER_GROUPS[best] if scores[best] > 0 else "无"

    def score(self, event: Event, store=None, now: datetime | None = None) -> ScoreBreakdown | None:
        """Score an event; returns None if a severe-risk keyword is present (drop)."""
        now = aware(now or datetime.now(timezone.utc))
        event, n_risky = self._without_risky_posts(event)
        h = self.hits(event)
        if h["risk_severe"]:
            return None
        w = self.weights
        comp: dict[str, float] = {}
        reasons: list[str] = []

        age_h = max(0.0, (now - aware(event.first_seen)).total_seconds() / 3600)
        fresh = 20 if age_h <= 24 else 15 if age_h <= 72 else 10 if age_h <= 168 else 5 if age_h <= 336 else 0
        reasons.append(f"信息差：首发距今 {age_h:.0f} 小时（+{fresh}）")
        has_zh = any(it.metrics.get("has_zh_readme") or has_cjk(it.title + it.text) for it in event.items)
        if not has_zh:
            fresh += 5
            reasons.append("信息差：未发现中文内容（+5）")
        comp["freshness"] = min(fresh, w.get("freshness", 25))

        if h.get("funding_noise"):
            # "raises $41M" is investor money, not customers paying: drop bare amounts, keep MRR/revenue words
            h["money_evidence"] = [k for k in h.get("money_evidence", []) if not k.startswith("$")]
            reasons.append(f"降噪：融资新闻（{'、'.join(h['funding_noise'])}），金额不算收入证据")
        ev = 8 * len(h.get("money_evidence", []))
        if any(it.source == "github" and it.metrics.get("stars", 0) >= 100 for it in event.items):
            ev += 4
        comp["evidence"] = min(ev, w.get("evidence", 20))
        if h.get("money_evidence"):
            reasons.append(f"证据：收入/付费信号 {'、'.join(h['money_evidence'])}")

        vel, vel_reason = self._velocity(event, store, now)
        comp["velocity"] = min(vel, w.get("velocity", 15))
        if vel_reason:
            reasons.append(vel_reason)

        bar = sum(len(h.get(g, [])) * BARRIER_PTS[g] for g in BARRIER_GROUPS)
        if any(it.source == "policy_watch" for it in event.items):
            bar += 8
            reasons.append("门槛：官方政策/价格页面发生变更（+8）")
        for g, label in BARRIER_GROUPS.items():
            if h.get(g):
                reasons.append(f"门槛：{label}命中 {'、'.join(h[g])}")
        topic = event.canonical_key[6:] if event.canonical_key.startswith("topic:") else None
        meta = event.meta or {}
        locked = bool(topic) and is_region_locked(topic, meta)
        if locked:
            bar += REGION_LOCK_PTS
            who = f"（{meta['vendor']}）" if meta.get("vendor") else ""
            reasons.append(f"门槛：{display(topic, meta)} 为境外厂商{who}产品，不对中国大陆直接提供服务（+{REGION_LOCK_PTS}）")
        alts = (meta.get("alts") or []) if topic else []
        if alts:
            pts = min(CLONE_MAX, CLONE_PTS * len(alts))
            bar += pts
            shown = "、".join(alts[:5]) + ("…" if len(alts) > 5 else "")
            reasons.append(f"复刻差：已冒出 {len(alts)} 个开源平替/复刻（{shown}），替代需求已被验证（+{pts}）")
        has_zh = any(it.metrics.get("has_zh_readme") or has_cjk(it.title + it.text) for it in event.items)
        copy_gap = not bar and bool(h.get("money_evidence")) and not has_zh
        if copy_gap:
            bar = COPY_GAP_PTS
            reasons.append(f"复刻差：海外已有收入证据、未见中文版（+{COPY_GAP_PTS}）")
        comp["barrier"] = min(bar, w.get("barrier", 20))

        demand_hits = h.get("service_demand", []) + h.get("zh_demand", [])
        comp["demand"] = min(4 * len(demand_hits), w.get("demand", 10))
        if h.get("service_demand"):
            reasons.append(f"需求：代办/求助信号 {'、'.join(h['service_demand'])}")
        if h.get("zh_demand"):
            reasons.append(f"需求：中文圈求助/扩散信号 {'、'.join(h['zh_demand'])}")

        if topic:
            comp["spread"] = min(self._spread(meta, event, reasons), w.get("spread", 10))

        comp["risk"] = max(0, w.get("risk", 10) - 4 * len(h["risk_flagged"]))
        if h["risk_flagged"]:
            reasons.append(f"风险：涉及 {'、'.join(h['risk_flagged'])}（-{4 * len(h['risk_flagged'])}）")

        pen: dict[str, float] = {}
        if h.get("late_signal"):
            pen["late_signal"] = -min(20, 5 * len(h["late_signal"]))
            reasons.append(f"晚期信号：{'、'.join(h['late_signal'])}（{pen['late_signal']:.0f}）")
        if self.no_signal_penalty and not (bar or h.get("money_evidence") or demand_hits):
            pen["no_gap_signal"] = -self.no_signal_penalty  # fresh + fast alone is not a gap
            reasons.append(f"无门槛/收入/需求信号（-{self.no_signal_penalty:.0f}）")

        if n_risky:
            reasons.append(f"风控：话题内 {n_risky} 条帖子含高风险词，已剔除后计分")
        total = max(0.0, min(100.0, sum(comp.values()) + sum(pen.values())))
        btype = self.classify(event, h)
        if btype == "无" and locked:
            btype = "访问门槛"
        if btype == "无" and len(alts) >= 2:
            btype = "复刻差"
        if btype == "无" and copy_gap:
            btype = "复刻差"
        return ScoreBreakdown(components=comp, penalties=pen, total=round(total, 1), reasons=reasons,
                              barrier_type=btype, hits=h)

    @staticmethod
    def _spread(meta: dict, event: Event, reasons: list[str]) -> float:
        """Topic breadth: distinct sources (all boards) + diffusion into mass-audience Chinese platforms."""
        srcs = set(meta.get("sources") or ()) | {it.source for it in event.items}
        zh = sorted(set(meta.get("zh_sources") or ()) & ZH_SPREAD)
        pts = min(5.0, max(0, len(srcs) - 2)) + min(6.0, 2.0 * len(zh))
        if len(srcs) > 2:
            reasons.append(f"扩散：横跨 {len(srcs)} 个信源（+{min(5, len(srcs) - 2)}）")
        if zh:
            reasons.append(f"扩散：国内 {'、'.join(zh)} 已在讨论（+{min(6, 2 * len(zh))}）")
        return pts

    @staticmethod
    def _velocity(event: Event, store, now: datetime) -> tuple[float, str]:
        cands: list[tuple[float, str]] = [(0.0, "")]
        if event.canonical_key.startswith("topic:"):
            recent = [it for it in event.items if (now - aware(it.published_at)).total_seconds() <= 86400]
            srcs = {it.source for it in recent}
            cands.append((len(recent) / 2 + 2 * len(srcs), f"热度：24h 内 {len(recent)} 条讨论，横跨 {len(srcs)} 个信源"))
        for it in event.items:
            m = it.metrics
            if it.source == "hackernews" and m.get("points"):
                cands.append((m["points"] / 20, f"增速：HN {m['points']} 分"))
            if it.source == "github" and "stars" in m:
                per_day = stars_per_day(it, store, now)
                cands.append((per_day / 200 * 15, f"增速：GitHub 约 {per_day:.0f} star/天"))
            if it.source == "reddit" and m.get("score"):
                cands.append((m["score"] / 50, f"增速：Reddit {m['score']} 赞"))
            if it.source == "producthunt" and m.get("votes"):
                cands.append((m["votes"] / 20, f"增速：Product Hunt {m['votes']} 票"))
            if it.source == "huggingface" and m.get("trendingScore"):
                cands.append((m["trendingScore"] / 20, f"增速：Hugging Face 热度 {m['trendingScore']:.0f}"))
            if it.source == "x" and (m.get("likes") or m.get("retweets")):
                eng = (m.get("likes") or 0) + 3 * (m.get("retweets") or 0)
                cands.append((eng / 80, f"增速：X {m.get('likes', 0)} 赞 / {m.get('retweets', 0)} 转"))
            if it.source in ("v2ex", "linuxdo") and (m.get("replies") or m.get("posts_count")):
                n = m.get("replies") or m.get("posts_count")
                cands.append((n / 10, f"增速：{it.source} {n} 回复"))
        best, why = max(cands, key=lambda c: c[0])
        return round(min(15.0, best), 1), why
