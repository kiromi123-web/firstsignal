"""Tech scoring v8 (2026-12-20, second round): a demand wave scores by its size, revenue evidence has to be a quote
that is in the material, and 「刚起步」 needs a launch date or a first sale written there."""

from datetime import datetime, timezone

from firstsignal import llm
from firstsignal.models import Event, RawItem, ScoreBreakdown
from test_scoring_rubric import INDIE_EARLY, RESALE_AD

WHEN = datetime(2026, 12, 20, tzinfo=timezone.utc)
# 「话题：Claude 封号/风控收紧」 as judged on 2026-12-20 (llm 37)
BAN_WAVE = dict(kind="需求吐槽", heat="爆发", cn_demand="明显", gap="A 用不上", cn_supply="很多", red_line="是", strength=7)


def it(i, src, title, text=""):
    return RawItem(source=src, layer="discussion", external_id=str(i), url=f"https://t/{i}", title=title, text=text,
                   published_at=WHEN)


def test_a_big_ban_wave_reaches_the_top_band_a_single_complaint_does_not():
    single = llm.rubric_score(BAN_WAVE, {"posts": 1, "sources": 1})[0]
    small = llm.rubric_score(BAN_WAVE, {"posts": 12, "sources": 2})[0]
    wave = llm.rubric_score(BAN_WAVE, {"posts": 277, "sources": 7})[0]
    assert single == llm.rubric_score(BAN_WAVE)[0] == 41                 # one post: unchanged (37 until red_line was a tag)
    assert single < small < wave and wave + llm.RULE_NUDGE_MAX >= 60       # ≈ 60 with the nudge a 277-post topic gets
    # 代充 cards are scored on heat like any offering, and quiet topics get nothing for their size
    assert llm.rubric_score(RESALE_AD, {"posts": 277, "sources": 7}) == llm.rubric_score(RESALE_AD)
    cold = {**BAN_WAVE, "heat": "冷"}
    assert llm.rubric_score(cold, {"posts": 40, "sources": 5}) == llm.rubric_score(cold)
    vendor = {**BAN_WAVE, "kind": "大厂发布"}
    assert llm.rubric_score(vendor, {"posts": 277, "sources": 7}) == llm.rubric_score(vendor)


def test_quote_found_verbatim_fuzzy_and_not_made_up():
    text = ("I make a booking tool for ski instructors. Last winter it was $12 a month. People cancelled in April. "
            "On average they stayed 4.2 months, so each one was worth about $50.")
    assert llm.quote_found("Last winter it was $12 a month", text)
    assert llm.quote_found("「Last winter it was $12 a month.」（作者自述）", text)          # our comment and quotes go
    assert llm.quote_found("Last winter it was $12 a month... each one was worth about $50", text)  # spliced pieces
    assert llm.quote_found("On average they stayed 4.2 months, so each was worth about $50", text)  # a slipped word
    assert not llm.quote_found("证据：收入/付费信号 $2,000", text)                          # our own rule text
    assert not llm.quote_found("On average they stayed 4.2 months, so each one was worth about $90", text)  # number
    assert not llm.quote_found("作者称月收入 600 美元", text)                                # a translation is no quote
    assert llm.quote_found("无", text) is None and llm.quote_found("", text) is None


def test_revenue_without_a_quote_in_the_material_is_no_revenue():
    ev = Event(id="e", canonical_key="url:x", title="LienNotice Audit", first_seen=WHEN, first_source="producthunt",
               items=[it(1, "producthunt", "LienNotice Audit", "Check lien deadlines for contractors.")])
    verdict = {"checks": {**INDIE_EARLY, "paid_quote": "证据：收入/付费信号 $2,000", "stage": "已跑通"}}
    llm.finalize(verdict, ev)
    assert verdict["ctx"]["paid_quote_ok"] is False
    assert verdict["score_parts"]["base"] == llm.RUBRIC_BASE["新工具无收入"] and "paid_quote_missing" in verdict["score_parts"]
    real = {"checks": {**INDIE_EARLY, "paid_quote": "Check lien deadlines for contractors", "stage": "已跑通"}}
    llm.finalize(real, ev)
    assert real["score_parts"]["base"] == llm.RUBRIC_BASE["独立产品赚钱"]
    # the rule reasons are in the prompt but not in the material a quote is checked against
    assert "规则评分理由" in llm._prompt(ev, ScoreBreakdown(total=50.0, reasons=["证据：收入/付费信号 $2,000"]))
    assert "$2,000" not in llm.material(ev)


def test_just_started_needs_a_launch_date_or_first_sale_in_the_material():
    ev = Event(id="e", canonical_key="url:y", title="Show HN: my invoice bot", first_seen=WHEN, first_source="hackernews",
               items=[it(1, "hackernews", "Show HN: my invoice bot", "Launched 3 weeks ago, 40 paying users at $9/month.")])
    base = {**INDIE_EARLY, "paid_quote": "40 paying users at $9/month", "stage": "刚起步"}
    dated = dict(checks={**base, "stage_quote": "Launched 3 weeks ago"})
    undated = dict(checks={**base, "stage_quote": "无"})
    llm.finalize(dated, ev)
    llm.finalize(undated, ev)
    assert dated["score_parts"]["stage"] == llm.RUBRIC_STAGE["刚起步"]
    assert "stage" not in undated["score_parts"] and dated["opportunity_score"] - undated["opportunity_score"] == 6


def test_finalize_counts_the_whole_lead_when_rescoring_a_partial_copy():
    items = [it(i, ["x", "v2ex", "reddit"][i % 3], f"Claude 又封号了 {i}") for i in range(40)]
    ev = Event(id="t", canonical_key="topic:claude-ban", title="话题：Claude 封号", items=items, first_seen=WHEN,
               first_source="x")
    small, full = {"checks": dict(BAN_WAVE)}, {"checks": dict(BAN_WAVE)}
    llm.finalize(small, ev)
    llm.finalize(full, ev, posts=277, sources=7)
    assert full["ctx"] == {"posts": 277, "sources": 7, "paid_quote_ok": False, "stage_quote_ok": False}
    assert full["opportunity_score"] > small["opportunity_score"]
