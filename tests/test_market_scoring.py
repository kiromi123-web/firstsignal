"""Market boards (2026-12-20): cn is scored from facts the judge fills in (cn_rubric) plus a ±6 nudge from the rule
score; stocks / crypto keep 0.4 × rule + 0.6 × verdict and never carry advice. Stored events can be judged again."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from firstsignal import llm, markets
from firstsignal.eventstore import EventStore
from firstsignal.models import Event, RawItem, ScoreBreakdown
from firstsignal.storage import Store

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
AI_HOT = dict(kind="AI 玩法", intent="明显", audience="大圈子", action="多条", window="有", concrete="没有", risk="否", strength=6,
              payer="想送长辈祝福的人", offer="代做定制视频", earn="能收钱")
FINE = dict(kind="政策监管", intent="没有", audience="大众", action="只能转述", window="没有", concrete="有", risk="是", strength=5)
CHAT = dict(kind="娱乐闲聊", intent="没有", audience="大众", action="只能转述", window="没有", concrete="没有", risk="否", strength=3)
PRICE = dict(kind="消费决策", intent="有一些", audience="大众", action="多条", window="没有", concrete="有", risk="否", strength=5,
             payer="要升级电脑的人", offer="二手配件回收转卖", earn="能收钱")


def cn(**c):
    return markets.cn_rubric(c)[0]


def test_cn_order_a_lead_people_will_look_up_beats_a_big_news_story():
    pv, fine, chat, price = cn(**AI_HOT), cn(**FINE), cn(**CHAT), cn(**PRICE)
    assert pv >= 60 and pv > price >= 50                               # both name who pays; the clearer demand is ahead
    assert fine <= 25 and chat <= 10                                   # a ¥4 亿 fine on four hot lists is not a lead
    assert pv - fine >= 35 and cn(**{**PRICE, "intent": "明显"}) >= 60
    assert cn(**{**AI_HOT, "intent": "没有"}) < pv - 20               # no search intent, no lead
    assert cn(**{**AI_HOT, "risk": "是"}) == pv                       # risk is a tag since 2026-12-20, no points
    assert markets.cn_rubric({"intent": "明显"}) is None                # no kind: not usable
    assert cn(**{**AI_HOT, "kind": "AI玩法"}) == cn(**{**AI_HOT, "kind": "AI 玩法"})


def test_cn_game_content_and_outing_guides_never_reach_the_feed():
    best = dict(intent="明显", audience="大众", action="多条", window="有", concrete="有", risk="否", strength=9)
    for kind in ("游戏动漫", "生活攻略"):
        assert cn(kind=kind, **best) + llm.rule_nudge(100.0) < 50
    assert cn(kind="消费决策", **best) + llm.rule_nudge(100.0) < 50           # everybody asks, nobody pays (no earn)
    paid = dict(best, payer="买不到周边的家长", offer="现货代购", earn="能收钱")
    assert cn(kind="消费决策", **paid) >= 60
    assert cn(kind="消费决策", **{**paid, "earn": "只能蹭流量"}) + 6 < 50
    assert cn(kind="生活攻略", **{**paid, "offer": "代填个税信息"}) >= 60      # who pays decides, not the sort of news
    assert cn(kind="消费决策", **{**paid, "payer": "没有"}) + 6 < 50          # a 能收钱 that names nobody


def test_cn_rule_score_only_nudges_stocks_keep_the_blend():
    lens_cn, lens_st = markets.MarketLens.load("cn"), markets.MarketLens.load("stocks")
    news = ScoreBreakdown(total=85.0, components={"confirm": 15.0})   # four hot lists
    lead = ScoreBreakdown(total=40.0, components={"confirm": 0.0})    # one community list
    markets.blend(news, {"opportunity_score": cn(**FINE), "one_liner_zh": "x"}, lens_cn)
    markets.blend(lead, {"opportunity_score": cn(**AI_HOT), "one_liner_zh": "x"}, lens_cn)
    assert news.total == cn(**FINE) + 5.2 and lead.total == cn(**AI_HOT) - 1.5
    assert news.components["rule"] == 85.0 and lead.total > news.total + 40
    st = ScoreBreakdown(total=50.0, components={"category": 30.0})
    markets.blend(st, {"opportunity_score": 80, "one_liner_zh": "x"}, lens_st)
    assert st.total == 0.4 * 50 + 0.6 * 80 and "rule" not in st.components


def test_rule_score_of_stored_market_events():
    old = ScoreBreakdown(total=62.0, components={"category": 24.0, "authority": 14.0, "freshness": 6.0, "llm": 70.0},
                         penalties={"routine": -15.0})
    assert markets.rule_score_of(old) == 29.0
    assert markets.rule_score_of(ScoreBreakdown(total=60.0, components={"rule": 41.0, "llm": 58.0})) == 41.0


def _reply(board_checks=None, score=55, advice=False):
    data = {"headline_zh": "新标题", "one_liner_zh": "建议买入，等它涨" if advice else "一句话", "opportunity_score": score,
            "category": "游戏动漫", "what_happened_zh": "w", "why_matters_zh": "y", "watch_points_zh": ["a"],
            "affected_zh": "a", "risk_zh": "r", "claim_status": "媒体报道"}
    if board_checks is not None:
        data = {"checks": board_checks, **data}
    return json.dumps(data, ensure_ascii=False)


def _ev(board, eid="e1", title="《某游戏》新角色 PV 登 B 站热门"):
    it = RawItem(source="bilibili_hot", layer="discussion", external_id=eid, url=f"https://b.test/{eid}", title=title,
                 published_at=NOW - timedelta(hours=3))
    return Event(id=eid, canonical_key=f"k:{eid}", title=title, items=[it], first_seen=it.published_at,
                 first_source=it.source, board=board)


def test_judge_scores_cn_from_facts_and_keeps_stocks_compliance(monkeypatch):
    systems = []

    def call(user, client=None, system=None, max_tokens=0, model=None):
        systems.append(system)
        return reply[0]
    monkeypatch.setattr(llm, "_call", call)
    reply = [_reply(AI_HOT, score=12)]
    out = markets.judge(_ev("cn"), ScoreBreakdown(total=40.0), markets.MarketLens.load("cn"))
    assert out["opportunity_score"] == cn(**AI_HOT) and out["score_parts"]["intent"] == 12   # not the model's 12
    assert '"checks": {"kind"' in systems[-1] and "opportunity_score 填 0" in systems[-1]
    reply[0] = _reply(None)
    assert markets.judge(_ev("cn"), ScoreBreakdown(total=40.0), markets.MarketLens.load("cn")) is None  # no facts
    reply[0] = _reply(None, score=72, advice=True)
    out = markets.judge(_ev("stocks", title="NVDA 8-K"), ScoreBreakdown(total=40.0), markets.MarketLens.load("stocks"))
    assert out["opportunity_score"] == 72 and "checks" not in systems[-1] and "建议买入" not in out["one_liner_zh"]


def test_rejudge_stored_rebuilds_old_cn_verdicts_only(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "t.db"))
    es = EventStore(store)
    lens = markets.MarketLens.load("cn")
    for eid, v in (("old1", 3), ("new1", 5)):
        ev = _ev("cn", eid)
        store.upsert_items(ev.items)
        bd = lens.score(ev, NOW)
        rule = bd.total
        markets.blend(bd, {"opportunity_score": 62, "one_liner_zh": "旧"}, markets.MarketLens({"name": "x", "board": "stocks"}))
        es.save_events([(ev, bd)], "cn", NOW)
        es.set_llm(eid, {"opportunity_score": 62, "_v": v, "_n_items": 1, "headline_zh": "旧"})
    monkeypatch.setattr(llm, "_call", lambda *a, **k: _reply(FINE))
    stats = markets.rejudge_stored(store, "cn", now=NOW, days=7)
    assert stats == {"due": 1, "done": 1, "failed": 0, "rule_updated": 0}
    row = store.conn.execute("SELECT score, breakdown_json, llm_json FROM events WHERE id='old1'").fetchone()
    bd, v = ScoreBreakdown.model_validate_json(row[1]), json.loads(row[2])
    assert v["_v"] == 5 and v["_score_before"] > row[0]
    assert bd.components["rule"] == rule and row[0] == round(cn(**FINE) + llm.rule_nudge(rule), 1)
    assert sum(r.startswith("LLM 研判") for r in bd.reasons) == 1
    assert store.conn.execute("SELECT json_extract(llm_json,'$._v') FROM events WHERE id='new1'").fetchone()[0] == 5
    store.close()


def test_wire_headlines_reach_the_stocks_judge(tmp_path, monkeypatch):
    """FinancialJuice headlines had no category and the default authority: "Micron Q1 Earnings" scored 8, below the
    judge floor, for good. Stored ones are rescored and judged; chatter stays below the floor."""
    store = Store(str(tmp_path / "t.db"))
    es = EventStore(store)
    old_lens = markets.MarketLens({"name": "stocks", "board": "stocks", "categories": {"业绩财报": 18}})
    for eid, title in (("mu", "Micron Q1 2027 Earnings| FJ"), ("talk", "US Commerce Secretary Lutnick: I do not know| FJ")):
        it = RawItem(source="telegram", layer="discussion", external_id=eid, url=f"https://t.me/FinancialJuice/{eid}",
                     title=title, published_at=NOW - timedelta(hours=1), metrics={"channel": "FinancialJuice"})
        store.upsert_items([it])
        ev = Event(id=eid, canonical_key=f"k:{eid}", title=title, items=[it], first_seen=it.published_at,
                   first_source="telegram", board="stocks")
        es.save_events([(ev, old_lens.score(ev, NOW))], "stocks", NOW)
    before = dict(store.conn.execute("SELECT id, score FROM events"))
    assert before["mu"] < 35                                          # what the old lens gave it
    monkeypatch.setattr(llm, "_call", lambda *a, **k: _reply(None, score=70))
    stats = markets.rejudge_stored(store, "stocks", now=NOW, days=7)
    assert stats == {"due": 1, "done": 1, "failed": 0, "rule_updated": 1}
    after = {r[0]: (r[1], r[2]) for r in store.conn.execute("SELECT id, score, llm_json FROM events")}
    assert after["mu"][1] and after["mu"][0] > 50 and after["talk"][1] is None and after["talk"][0] == before["talk"] + 6
    store.close()
