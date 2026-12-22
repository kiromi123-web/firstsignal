"""Tech scoring v9 (2026-12-20, third round): the judge's own plus or minus (adjust ±10 with a reason) on top of the
rubric, shown on the card; vendor ban themes are 需求吐槽 however many 代充 ads ride along."""

import json
from datetime import datetime, timezone

import pytest

from firstsignal import llm, pipeline, themes
from firstsignal.models import Event, RawItem, ScoreBreakdown
from test_rejudge import NOW, _lead, db  # noqa: F401  (fixture)
from test_scoring_rubric import INDIE_EARLY, RESALE_AD, VENDOR_HOT
from test_scoring_rubric_v8 import BAN_WAVE

WHEN = datetime(2026, 12, 20, tzinfo=timezone.utc)


def with_adjust(checks, adjust, reason="作者公开了完整获客渠道", ctx=None):
    return llm.rubric_score(checks, ctx, {"adjust": adjust, "adjust_reason": reason})


def test_adjust_is_added_clamped_and_needs_a_reason():
    base = llm.rubric_score(VENDOR_HOT)[0]
    assert with_adjust(VENDOR_HOT, 6)[0] == base + 6
    assert with_adjust(VENDOR_HOT, -4)[0] == base - 4
    assert with_adjust(VENDOR_HOT, 25)[0] == base + llm.ADJUST_MAX      # clamped to ±10
    assert with_adjust(VENDOR_HOT, -25)[0] == base - llm.ADJUST_MAX
    assert with_adjust(VENDOR_HOT, "+7")[0] == base + 7                  # "+7" as a string
    assert with_adjust(VENDOR_HOT, "很好")[0] == base                     # not a number → 0
    parts = with_adjust(VENDOR_HOT, 6, reason="")[1]
    assert with_adjust(VENDOR_HOT, 6, reason="")[0] == base and "adjust" not in parts and parts["adjust_rejected"] == 0
    assert with_adjust(VENDOR_HOT, 6, reason="无")[0] == base            # 「无」 is no reason
    assert with_adjust(VENDOR_HOT, 0, reason="")[1] == llm.rubric_score(VENDOR_HOT)[1]   # 0: nothing recorded
    assert llm.rubric_score(VENDOR_HOT, None, None) == llm.rubric_score(VENDOR_HOT)


def test_no_plus_for_news_ads_and_red_line_leads_take_one():
    news = dict(kind="新闻其他", gap="无", cn_supply="有一些", strength=8)
    assert with_adjust(news, 10)[0] == llm.rubric_score(news)[0]
    assert with_adjust(news, 10)[1]["adjust_rejected"] == 0
    assert with_adjust(news, -10)[1]["adjust"] == -10
    # since 2026-12-20 a 代充 offer or a red-line lead takes a plus like any other lead
    assert with_adjust(RESALE_AD, 6)[0] == llm.rubric_score(RESALE_AD)[0] + 6
    assert with_adjust({**VENDOR_HOT, "red_line": "是"}, 6)[0] == llm.rubric_score(VENDOR_HOT)[0] + 6
    # a revenue claim without a found quote is scored as a new tool: a plus is allowed there, it is not junk
    unproven = with_adjust({**INDIE_EARLY, "paid_quote": "x"}, 5, ctx={"paid_quote_ok": False})[1]
    assert unproven["base"] == llm.RUBRIC_BASE["新工具无收入"] and unproven["adjust"] == 5
    assert with_adjust(INDIE_EARLY, 10)[0] <= 100


def test_a_ban_theme_is_demand_even_when_the_judge_says_resale():
    ad_said = {**RESALE_AD, "heat": "爆发", "cn_demand": "明显", "gap": "A 用不上", "cn_supply": "很多"}
    ctx = {"posts": 43, "sources": 4, "theme": "ban"}
    score, parts = llm.rubric_score(ad_said, ctx)
    assert parts["base"] == llm.RUBRIC_BASE["需求吐槽"] and parts["theme_kind"] == 0 and "scale" in parts
    assert score == llm.rubric_score({**ad_said, "kind": "需求吐槽"}, {"posts": 43, "sources": 4})[0]
    assert llm.rubric_score(BAN_WAVE, ctx) == llm.rubric_score(BAN_WAVE, {"posts": 43, "sources": 4})  # already demand
    # a resale theme, or no theme, keeps what the judge said
    assert llm.rubric_score(ad_said, {**ctx, "theme": "resale"})[1]["base"] == llm.RUBRIC_BASE["代充卖号"]
    assert llm.rubric_score(ad_said, {"posts": 43})[1]["base"] == llm.RUBRIC_BASE["代充卖号"]


def _ban_event():
    meta = themes.meta("gpt-ban")
    items = [RawItem(source=s, layer="discussion", external_id=str(i), url=f"https://t/{i}", title=f"ChatGPT 又封号了 {i}",
                     text="号被封了，求稳定的替代", published_at=WHEN) for i, s in enumerate(["v2ex", "x", "telegram"] * 4)]
    return Event(id="ban", canonical_key="topic:gpt-ban", title="话题：ChatGPT 封号/风控收紧（12 条讨论）", items=items,
                 first_seen=WHEN, first_source="v2ex", meta=meta)


def test_the_judge_is_told_a_ban_theme_is_demand_and_finalize_holds_it():
    ev = _ban_event()
    assert llm.BAN_THEME_HINT in llm._prompt(ev, ScoreBreakdown(total=50.0))
    resale = Event(**{**ev.model_dump(), "canonical_key": "topic:gpt-resale", "meta": themes.meta("gpt-resale")})
    assert llm.BAN_THEME_HINT not in llm._prompt(resale, ScoreBreakdown(total=50.0))
    verdict = {"checks": {**RESALE_AD, "heat": "爆发", "cn_demand": "明显", "gap": "A 用不上"}, "adjust": 0}
    llm.finalize(verdict, ev)
    assert verdict["ctx"]["theme"] == "ban" and verdict["score_parts"]["base"] == llm.RUBRIC_BASE["需求吐槽"]


def test_parse_keeps_adjust_and_blend_shows_the_reason_on_the_card(monkeypatch):
    reply = json.dumps({"checks": dict(VENDOR_HOT), "adjust": 6, "adjust_reason": "官方和大量用户反复证实需求",
                        "one_liner_zh": "一句话", "barrier_desc_zh": "b", "bridge_ideas_zh": ["a", "b", "c"], "risk_zh": "r",
                        "barrier_type": "访问门槛"}, ensure_ascii=False)
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: reply)
    ev = _ban_event()
    out = llm.enrich(ev, ScoreBreakdown(total=50.0))
    assert out["adjust"] == 6 and out["adjust_reason"] == "官方和大量用户反复证实需求"
    assert out["score_parts"]["adjust"] == 6
    bd = llm.blend(ScoreBreakdown(total=50.0, reasons=["规则理由"]), out)
    assert bd.reasons[0].startswith(f"LLM 研判：{out['opportunity_score']} 分")
    assert bd.reasons[1] == "研判加分 +6：官方和大量用户反复证实需求" and bd.reasons[2] == "规则理由"
    out2 = {**out, "score_parts": {**out["score_parts"], "adjust": -3}, "adjust_reason": "只对少数专业人群有用"}
    assert llm.blend(ScoreBreakdown(total=50.0), out2).reasons[1] == "研判减分 -3：只对少数专业人群有用"
    # no adjust → the card reads as before
    plain = {k: v for k, v in out.items() if k != "score_parts"} | {"score_parts": llm.rubric_score(VENDOR_HOT)[1]}
    assert not any(r.startswith("研判") for r in llm.blend(ScoreBreakdown(total=50.0), plain).reasons)


def test_reblend_and_stored_theme_leads_keep_the_adjust_and_theme(db, monkeypatch):  # noqa: F811
    store, es = db
    _lead(store, es, "cur", total=70.0, v=llm.VERDICT_VERSION)
    row = store.conn.execute("SELECT llm_json FROM events WHERE id='cur'").fetchone()
    v = json.loads(row["llm_json"]) | {"checks": dict(VENDOR_HOT), "adjust": 5, "adjust_reason": "需求被反复证实"}
    store.conn.execute("UPDATE events SET llm_json=? WHERE id='cur'", (json.dumps(v, ensure_ascii=False),))
    store.conn.commit()
    monkeypatch.setattr(llm, "_call", lambda *a, **k: pytest.fail("no model call"))
    pipeline.reblend_stored(store, now=NOW)
    ev = es.get_event("cur")
    assert ev["llm"]["opportunity_score"] == llm.rubric_score(VENDOR_HOT)[0] + 5
    assert "研判加分 +5：需求被反复证实" in ev["reasons"]
    # a stored theme card is rebuilt with its theme, so the judge gets the same prompt as in a run
    store.conn.execute("UPDATE events SET canonical_key='topic:gpt-ban' WHERE id='cur'")
    stored = store.conn.execute("SELECT * FROM events WHERE id='cur'").fetchone()
    ev2, _, _ = pipeline._stored_event(store, stored)
    assert ev2.meta.get("theme") == "ban" and llm.BAN_THEME_HINT in llm._prompt(ev2, ScoreBreakdown(total=50.0))
