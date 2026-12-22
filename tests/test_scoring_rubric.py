"""Tech scoring (2026-12-20): the judge fills in facts, rubric_score() turns them into the opportunity score, and the
rule score only nudges it. What must hold: revenue evidence + nobody does it in Chinese + new > vendor launch >
代充 ads / crowded markets; a verdict that says no can't be lifted by post count."""

from firstsignal import llm, pipeline
from firstsignal.models import ScoreBreakdown


def score(**checks):
    return llm.rubric_score(checks)[0]


INDIE_EARLY = dict(kind="独立产品赚钱", paid="自述", stage="刚起步", copyable="能照做", novelty="新玩法", heat="冷",
                   gap="B 没人做", cn_supply="没看到", red_line="否", strength=5)
VENDOR_HOT = dict(kind="大厂发布", paid="无", stage="不适用", copyable="不适用", heat="爆发", cn_demand="明显",
                  gap="A 用不上", cn_supply="有一些", red_line="否", strength=5)
RESALE_AD = dict(kind="代充卖号", paid="无", heat="一般", gap="无", cn_supply="有一些", red_line="是", strength=3)


def test_the_order_the_product_needs():
    indie, vendor, ad = score(**INDIE_EARLY), score(**VENDOR_HOT), score(**RESALE_AD)
    assert indie >= 70 and indie - vendor >= 15 and vendor - ad >= 20
    crowded = score(**{**INDIE_EARLY, "cn_supply": "很多", "novelty": "常见品类"})
    mature = score(**{**INDIE_EARLY, "stage": "成熟公司"})
    assert crowded < vendor and mature < indie - 15
    assert score(**{**INDIE_EARLY, "copyable": "产品未公开", "novelty": "不知道"}) < 50   # a revenue screenshot, no product
    quiet_vendor = score(**{**VENDOR_HOT, "heat": "冷", "cn_demand": "没看到"})
    assert quiet_vendor < 30                                              # a 2-post vendor rumour sinks


def test_facts_not_numbers():
    assert score(**{**INDIE_EARLY, "paid": "无"}) < 45                     # "makes money" without any paid word
    assert llm.rubric_score({"kind": "红线", "strength": 9}) is None     # not a kind since 2026-12-20 (it scored 0)
    assert score(kind="新闻其他", gap="无", cn_supply="很多", strength=3) == 4     # floor 1 + strength, not a pile at 0
    assert score(kind="新闻其他", gap="无", cn_supply="很多", strength=1) == 2
    assert llm.rubric_score({"paid": "自述"}) is None                     # old-style checks: the model's number stands
    # free-text answers are matched to the option they name
    assert score(**{**INDIE_EARLY, "gap": "B（没人做中文版）", "paid": "自述（推文）"}) == score(**INDIE_EARLY)
    strengths = {score(**{**INDIE_EARLY, "strength": s}) for s in range(10)}
    assert len(strengths) == 10                                           # within a band the judge still separates leads
    _, parts = llm.rubric_score(INDIE_EARLY)
    assert sum(parts.values()) == score(**INDIE_EARLY) and parts["stage"] == llm.RUBRIC_STAGE["刚起步"]


def test_parse_uses_the_rubric_and_keeps_every_check():
    raw = ('{"checks": {"kind": "独立产品赚钱", "paid": "自述", "paid_quote": "q", "stage": "刚起步", "copyable": "能照做",'
           ' "novelty": "新玩法", "heat": "冷", "cn_demand": "不适用", "gap": "B 没人做", "gap_detail": "d", "cn_supply": "没看到",'
           ' "red_line": "否", "strength": 6}, "opportunity_score": 55, "barrier_type": "复刻差", "one_liner_zh": "a",'
           ' "barrier_desc_zh": "b", "bridge_ideas_zh": ["c"], "risk_zh": "d"}')
    out = llm._parse(raw)
    assert out["opportunity_score"] == 50 + 4 + llm.RUBRIC_STAGE["刚起步"] + 6 + 8 + 6 and out["score_parts"]["strength"] == 6
    assert out["checks"]["strength"] == "6" and len(out["checks"]) == 13


def test_post_count_cannot_lift_a_verdict_that_says_no():
    big_topic = ScoreBreakdown(total=95.0)                                 # 111 posts hit every keyword group
    llm.blend(big_topic, {"opportunity_score": 12, "one_liner_zh": "x"})
    assert big_topic.total == 18.0 and big_topic.components == {"llm": 12.0, "rule": 95.0}
    weak_rules = ScoreBreakdown(total=10.0)
    llm.blend(weak_rules, {"opportunity_score": 80})
    assert weak_rules.total == 74.0
    assert llm.rule_nudge(50) == 0 and llm.rule_nudge(1000) == llm.RULE_NUDGE_MAX


def test_an_unjudged_lead_waits_below_the_judged_ones():
    bd = ScoreBreakdown(total=92.0, reasons=["热度：24h 内 80 条讨论"])
    pipeline.cap_unjudged(bd)
    assert bd.total == pipeline.UNJUDGED_CAP and bd.penalties == {"unjudged": -52.0}
    assert pipeline.rule_score_of(bd) == 92.0                              # rescoring gets the rule score back
    small = ScoreBreakdown(total=30.0)
    pipeline.cap_unjudged(small)
    assert small.total == 30.0 and small.penalties == {}


def test_rule_score_of_old_and_new_breakdowns():
    old = ScoreBreakdown(total=52.0, components={"llm": 80.0}, penalties={"zh_saturated": -10.0})
    assert pipeline.rule_score_of(old) == 35.0                            # (52 + 10 − 48) / 0.4
    new = ScoreBreakdown(total=20.0, components={"llm": 12.0, "rule": 95.0})
    assert pipeline.rule_score_of(new) == 95.0


def test_a_topic_judge_reads_across_sources_not_five_copies_of_one_reply():
    from datetime import datetime, timezone
    from firstsignal.models import Event, RawItem
    when = datetime(2026, 12, 20, tzinfo=timezone.utc)

    def it(i, src, title):
        return RawItem(source=src, layer="discussion", external_id=str(i), url=f"https://t/{i}", title=title, published_at=when)
    ads = [it(i, "x", f"@user{i} 这家中转站号池很大，主要是做claude") for i in range(5)]
    rest = [it(10, "x", "Grok can now edit videos"), it(11, "hackernews", "Grok Imagine API"), it(12, "v2ex", "Grok 怎么注册")]
    ev = Event(id="t", canonical_key="topic:grok", title="话题：Grok", items=ads + rest, first_seen=when, first_source="x")
    picked = llm.sample_items(ev.items, llm.TOPIC_SAMPLE)
    assert [p.external_id for p in picked] == ["10", "11", "12", "0"]      # originals first, one copy of the reply
    prompt = llm._prompt(ev, ScoreBreakdown(total=50.0))
    assert "话题共 8 条讨论" in prompt and prompt.count("号池很大") == 1
