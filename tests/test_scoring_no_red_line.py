"""2026-12-20: no red lines in the score. 代充 / 卖号 / red-line leads are scored on their facts like any other lead;
red_line (tech) and risk (cn) are tags on the card; risk words in the rules are tags, not a drop or a penalty."""

import json
from datetime import datetime, timezone

import pytest

from firstsignal import llm, markets, pipeline
from firstsignal.eventstore import EventStore
from firstsignal.models import Event, RawItem, ScoreBreakdown
from firstsignal.storage import Store
from test_rejudge import NOW, _lead, db  # noqa: F401  (fixture)

# compute.cheap on HN (466 points): a shop selling cheap inference, no sales figure
CHEAP_INFERENCE = dict(kind="代充卖号", paid="无", stage="不适用", traction="不适用", copyable="能照做", novelty="新玩法",
                       heat="爆发", cn_demand="明显", gap="A 用不上", cn_supply="有一些", red_line="是", strength=6)


def test_no_check_takes_points_for_what_a_lead_is_about():
    base, parts = llm.rubric_score(CHEAP_INFERENCE)
    assert "red_line" not in parts and "cn_supply" not in parts          # 有一些, as the judge said, not a fixed 很多 (-14)
    assert base == llm.rubric_score({**CHEAP_INFERENCE, "red_line": "否"})[0]
    # an offer is scored like any offering: heat, Chinese demand, novelty, supply
    assert parts == {"base": 24, "novelty": 6, "heat": 4, "cn_demand": 10, "strength": 6} and base == 50
    assert llm.rubric_score({**CHEAP_INFERENCE, "cn_supply": "没看到"})[0] == base + 8
    assert llm.rubric_score({**CHEAP_INFERENCE, "cn_supply": "很多"})[0] == base - 14
    # a 代充 shop with sales in the material scores like a product that makes money
    selling = {**CHEAP_INFERENCE, "paid": "自述", "stage": "刚起步", "traction": "起量快"}
    s, p = llm.rubric_score(selling, {"paid_quote_ok": True, "stage_quote_ok": True})
    assert p["base"] == llm.RUBRIC_BASE["独立产品赚钱"] and p["paid"] == 4 and p["traction"] == 10 and s > base + 30
    s2, p2 = llm.rubric_score(selling, {"paid_quote_ok": False, "stage_quote_ok": True})   # quote not in the posts
    assert p2["base"] == 24 and "paid" not in p2 and "paid_quote_missing" in p2
    # same facts, any kind of offer: a tool without revenue and a 代充 offer score the same
    tool = {**CHEAP_INFERENCE, "kind": "新工具无收入"}
    assert llm.rubric_score(tool)[0] == base - 10                        # the 代充 offer also counts Chinese demand
    assert "红线" not in llm.RUBRIC_BASE and not hasattr(llm, "RUBRIC_RED_LINE")


def test_a_red_line_kind_from_habit_is_judged_again(monkeypatch):
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    reply = {"checks": {**CHEAP_INFERENCE, "kind": "红线"}, "one_liner_zh": "a", "barrier_desc_zh": "b",
             "bridge_ideas_zh": ["a", "b", "c"], "risk_zh": "r", "opportunity_score": 0}
    monkeypatch.setattr(llm, "_call", lambda *a, **k: json.dumps(reply, ensure_ascii=False))
    ev = Event(id="e", canonical_key="url:x", title="t", first_seen=NOW, first_source="hackernews",
               items=[RawItem(source="hackernews", layer="discussion", external_id="1", url="https://t/1", title="t",
                              published_at=NOW)])
    assert llm.enrich(ev, ScoreBreakdown(total=50.0)) is None             # not scored 0: retried next run
    reply["checks"]["kind"] = "代充卖号"
    out = llm.enrich(ev, ScoreBreakdown(total=50.0))
    assert out["opportunity_score"] == llm.rubric_score(CHEAP_INFERENCE)[0]


def test_a_minus_for_the_topic_does_not_count_a_minus_for_a_fact_does():
    for reason in ("主打「无审查」内容过滤，国内合规上不能照做", "成人向内容，受众敏感", "代充广告"):
        parts = llm.rubric_score(CHEAP_INFERENCE, None, {"adjust": -3, "adjust_reason": reason})[1]
        assert "adjust" not in parts and parts["adjust_rejected"] == 0
    parts = llm.rubric_score(CHEAP_INFERENCE, None, {"adjust": -3, "adjust_reason": "产品已经停服"})[1]
    assert parts["adjust"] == -3


def test_red_line_is_a_tag_on_the_card():
    v = {"opportunity_score": 50, "checks": dict(CHEAP_INFERENCE), "score_parts": {}, "one_liner_zh": "x"}
    bd = llm.blend(ScoreBreakdown(total=50.0), v)
    assert bd.total == 50.0 and bd.reasons[-1] == llm.RED_LINE_TAG
    v["checks"]["red_line"] = "否"
    assert llm.RED_LINE_TAG not in llm.blend(ScoreBreakdown(total=50.0), v).reasons


def test_the_judge_sees_a_post_s_numbers():
    it = RawItem(source="hackernews", layer="discussion", external_id="1", url="https://t/1", title="compute.cheap",
                 published_at=NOW, metrics={"points": 466, "num_comments": 221, "comments": 221, "board": "tech"})
    assert llm.engagement(it) == "（466 分 / 221 评论）"
    ev = Event(id="e", canonical_key="url:x", title="t", first_seen=NOW, first_source="hackernews", items=[it])
    assert "compute.cheap https://t/1（466 分 / 221 评论）" in llm._prompt(ev, ScoreBreakdown(total=50.0))
    assert llm.engagement(it.model_copy(update={"metrics": {}})) == ""


def test_the_prompt_has_no_red_line_scoring_left():
    assert "红线" not in llm.SYSTEM and "一律算「很多」" not in llm.SYSTEM
    assert "不影响分数" in llm.SYSTEM                                     # red_line is still asked, as a tag


def test_a_stored_lead_gets_its_risk_points_back_when_rescored(db, monkeypatch):  # noqa: F811
    store, es = db
    _lead(store, es, "ad", total=30.0, v=llm.VERDICT_VERSION)
    row = store.conn.execute("SELECT breakdown_json, llm_json FROM events WHERE id='ad'").fetchone()
    bd = ScoreBreakdown.model_validate_json(row["breakdown_json"])
    bd.components.update(risk=2.0, rule=40.0)
    bd.reasons.append("风险：涉及 代充、日抛号（-8）")
    v = json.loads(row["llm_json"]) | {"checks": dict(CHEAP_INFERENCE)}
    store.conn.execute("UPDATE events SET breakdown_json=?, llm_json=? WHERE id='ad'", (bd.model_dump_json(), json.dumps(v)))
    store.conn.commit()
    monkeypatch.setattr(llm, "_call", lambda *a, **k: pytest.fail("no model call"))
    pipeline.reblend_stored(store, now=NOW)
    ev = es.get_event("ad")
    assert ev["components"]["risk"] == 10 and ev["components"]["rule"] == 48.0
    assert "风险标签：代充、日抛号（标签，不扣分）" in ev["reasons"] and llm.RED_LINE_TAG in ev["reasons"]
    assert ev["score"] == llm.rubric_score(CHEAP_INFERENCE)[0] + llm.rule_nudge(48.0)


def test_cn_risk_is_a_tag_and_stored_cn_scores_are_rebuilt_without_the_model(db, monkeypatch):  # noqa: F811
    store, es = db
    checks = dict(kind="游戏动漫", intent="明显", audience="大圈子", action="多条", window="有", concrete="没有", risk="是", strength=6)
    assert markets.cn_rubric(checks)[0] == markets.cn_rubric({**checks, "risk": "否"})[0]
    _lead(store, es, "hot", total=40.0, board="cn")
    old = {"opportunity_score": 47, "checks": checks, "_v": markets.verdict_version("cn"), "one_liner_zh": "x",
           "score_parts": {"risk": -15}}
    bd = ScoreBreakdown(total=45.0, components={"heat": 30.0, "rule": 40.0, "llm": 47.0},
                        reasons=["LLM 研判：47 分，规则分 40 微调 -1.5 — x"])
    store.conn.execute("UPDATE events SET breakdown_json=?, llm_json=? WHERE id='hot'",
                       (bd.model_dump_json(), json.dumps(old, ensure_ascii=False)))
    store.conn.commit()
    monkeypatch.setattr(llm, "_call", lambda *a, **k: pytest.fail("no model call"))
    assert markets.reblend_stored(store, "cn", now=NOW) == {"seen": 1, "done": 1, "changed": 1}
    ev = es.get_event("hot")
    now_score = markets.cn_rubric(checks)[0]
    assert ev["llm"]["opportunity_score"] == now_score and ev["score"] == now_score - 1.5
    assert markets.CN_RISK_TAG in ev["reasons"] and sum(r.startswith("LLM 研判") for r in ev["reasons"]) == 1
    assert markets.reblend_stored(store, "cn", now=NOW)["changed"] == 0   # settled
