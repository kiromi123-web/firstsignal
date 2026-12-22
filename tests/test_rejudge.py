"""Leads outside the scan window are judged again when the judge changes; briefs are written from the posts' text."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from firstsignal import launch, llm, pipeline
from firstsignal.eventstore import EventStore
from firstsignal.models import Event, RawItem, ScoreBreakdown
from firstsignal.storage import Store

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
SEEN = NOW - timedelta(days=4)          # last run that had the lead in its window
POST = "We charge brands per post and hit $22k/mo with six people. Signup needs a US phone number."


@pytest.fixture
def db(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    yield store, EventStore(store)
    store.close()


def _lead(store, es, eid, total=62.0, old_llm=80, v=None, when=SEEN, penalties=None, zh=None, board="tech"):
    """A stored lead as a run leaves it: rule score blended with the model's, verdict of version `v`."""
    it = RawItem(source="x", layer="money", external_id=eid, url=f"https://x.test/{eid}", title=f"AI influencer agency {eid}",
                 text=POST, published_at=when - timedelta(hours=5), metrics={"likes": 200})
    store.upsert_items([it])
    ev = Event(id=eid, canonical_key=f"k:{eid}", title=it.title, items=[it], first_seen=it.published_at, first_source="x", board=board)
    bd = ScoreBreakdown(total=total, barrier_type="访问门槛", components={"money": 20.0, "llm": float(old_llm)},
                        penalties=penalties or {},
                        reasons=[f"LLM 研判：{old_llm} 分（规则 35 × 0.4 + LLM × 0.6） — 旧结论", "证据：收入/付费信号 $22k",
                                 "中文圈 0 帖（V2EX「x」），信息差仍在"])
    es.save_events([(ev, bd)], "barrier_gap", when)
    verdict = {"opportunity_score": old_llm, "barrier_type": "访问门槛", "one_liner_zh": "旧结论", "barrier_desc_zh": "b",
               "bridge_ideas_zh": ["卖教程，定价 99-199 元"], "risk_zh": "r", "_v": llm.VERDICT_VERSION - 1 if v is None else v, "_n_items": 1}
    if zh:
        verdict["zh_check"] = zh
    es.set_llm(eid, verdict)
    return eid


def _judge(monkeypatch, score=30, fail=()):
    seen = {}

    def call(user, client=None, system=None, max_tokens=0, model=None):
        eid = user.split("AI influencer agency ")[1].split()[0].split("\n")[0]
        seen[eid] = user
        if eid in fail:
            raise RuntimeError("down")
        return json.dumps({"checks": {"paid": "自述", "red_line": "否"}, "opportunity_score": score, "barrier_type": "复刻差",
                           "one_liner_zh": "新结论", "barrier_desc_zh": "国内没人做", "risk_zh": "r", "headline_zh": "新标题",
                           "bridge_ideas_zh": ["拆解月入 2.2 万美元的做法", "开代运营服务，定价 500-2000 元/月，先接 3 单", "c"]},
                          ensure_ascii=False)
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(llm, "_call", call)
    return seen


def test_only_outdated_leads_outside_the_window_are_judged_again(db, monkeypatch):
    store, es = db
    zh = {"term": "x", "total": 0, "checked_at": SEEN.isoformat()}
    _lead(store, es, "old", total=62.0, old_llm=80, zh=zh)
    _lead(store, es, "current", v=llm.VERDICT_VERSION)                       # already by the current prompt
    _lead(store, es, "inwindow", when=NOW)                                   # this run handles it itself
    _lead(store, es, "weak", total=30.0, old_llm=40)                         # below the line: nobody sees it
    _lead(store, es, "ancient", when=NOW - timedelta(days=45))
    _lead(store, es, "stocks", board="stocks")
    _lead(store, es, "broken", total=70.0)
    seen = _judge(monkeypatch, score=30, fail={"broken"})
    before = {r["id"]: dict(r) for r in store.conn.execute("SELECT * FROM events")}

    stats = pipeline.rejudge_outdated(store, 40, before=NOW, now=NOW)
    assert stats == {"due": 2, "done": 1, "failed": 1, "below": 1} and set(seen) == {"old", "broken"}
    # the judge read the post itself and the rule reasons — not the previous verdict, not later additions
    assert POST in seen["old"] and "证据：收入/付费信号 $22k" in seen["old"]
    assert "旧结论" not in seen["old"] and "中文圈" not in seen["old"]

    after = {r["id"]: dict(r) for r in store.conn.execute("SELECT * FROM events")}
    assert {k: v for k, v in after.items() if k != "old"} == {k: v for k, v in before.items() if k != "old"}   # a failed call changes nothing
    ev = es.get_event("old")
    assert ev["score"] == 27.8          # rule 35 = (62 − 0.6 × 80) / 0.4, worked back; 30 + 0.15 × (35 − 50)
    assert ev["updated_at"] == before["old"]["updated_at"] and ev["first_seen"] == before["old"]["first_seen"]
    assert ev["barrier_type"] == "复刻差" and ev["components"] == {"money": 20.0, "llm": 30.0, "rule": 35.0}
    assert [r for r in ev["reasons"] if r.startswith("LLM 研判")] == ["LLM 研判：30 分，规则分 35 微调 -2.2 — 新结论"]
    assert "中文圈 0 帖（V2EX「x」），信息差仍在" in ev["reasons"]
    v = ev["llm"]
    assert v["_v"] == llm.VERDICT_VERSION and v["_n_items"] == 1 and v["_score_before"] == 62.0 and v["zh_check"] == zh
    assert v["headline_zh"] == "新标题" and v["checks"]["red_line"] == "否"
    # the same check as for any new verdict: the post states $22k, nobody stated 500-2000 元
    assert v["bridge_ideas_zh"] == ["拆解月入 2.2 万美元的做法", "开代运营服务，先接 3 单", "c"]

    assert pipeline.rejudge_outdated(store, 40, before=NOW, now=NOW)["due"] == 1     # only the failed one is left


def test_a_saturation_penalty_and_the_floor_survive_the_new_score(db, monkeypatch):
    store, es = db
    crowded = {"term": "x", "total": 25, "checked_at": SEEN.isoformat()}        # V2EX ≥ 20 posts
    _lead(store, es, "pen", total=52.0, old_llm=80, penalties={"zh_saturated": -10.0}, zh=crowded)   # (35×0.4 + 80×0.6) − 10
    _lead(store, es, "low", total=41.0, old_llm=70)                             # rule worked back = 0 (floor)
    _judge(monkeypatch, score=90)
    assert pipeline.rejudge_outdated(store, 40, before=NOW, now=NOW)["done"] == 2
    pen = es.get_event("pen")
    assert pen["score"] == 77.8 and pen["penalties"] == {"zh_saturated": -10.0}   # 90 − 2.2 − 10, from the stored check
    assert "规则分 35 " in pen["reasons"][0]                                   # the rule score is worked out without the penalty
    assert es.get_event("low")["score"] == 84.0 and es.get_event("low")["components"]["rule"] == 0.0
    _judge(monkeypatch, score=0)
    monkeypatch.setattr(llm, "VERDICT_VERSION", llm.VERDICT_VERSION + 1)
    assert pipeline.rejudge_outdated(store, 40, before=NOW, now=NOW, limit=1)["done"] == 1   # highest score first
    assert es.get_event("low")["score"] == 0.0 and es.get_event("pen")["score"] == 77.8
    # the second time round the rule score comes from components["rule"], not worked back from the total
    assert pipeline.rejudge_outdated(store, 40, before=NOW, now=NOW)["done"] == 1
    assert es.get_event("pen")["score"] == 0.0 and es.get_event("pen")["components"]["rule"] == 35.0


def test_rescoring_does_not_charge_a_crowded_market_twice(db, monkeypatch):
    store, es = db
    crowded = {"term": "x", "total": 25, "checked_at": SEEN.isoformat()}
    _lead(store, es, "ad", total=52.0, old_llm=80, penalties={"zh_saturated": -10.0}, zh=crowded)
    seen = _judge(monkeypatch)

    def call(user, client=None, system=None, max_tokens=0, model=None):   # the judge already says: plenty in Chinese
        seen["ad"] = user
        return json.dumps({"checks": {"kind": "代充卖号", "paid": "无", "gap": "A 用不上", "cn_supply": "很多",
                                      "red_line": "是", "strength": 2},
                           "barrier_type": "支付门槛", "one_liner_zh": "代充广告", "barrier_desc_zh": "只收外币卡",
                           "risk_zh": "r", "bridge_ideas_zh": ["a", "b", "c"]}, ensure_ascii=False)
    monkeypatch.setattr(llm, "_call", call)
    assert pipeline.rejudge_outdated(store, 0, before=NOW, now=NOW)["done"] == 1
    ev = es.get_event("ad")
    assert ev["llm"]["opportunity_score"] == 12 and ev["penalties"] == {}            # 24 − 14 + 2, no second −10
    assert ev["score"] == 9.8 and ev["llm"]["zh_check"] == crowded


def test_a_brief_is_written_from_the_text_of_the_posts(db, monkeypatch):
    store, es = db
    _lead(store, es, "e1", v=llm.VERDICT_VERSION, when=NOW)
    ev = es.get_event("e1")
    assert "text" not in ev["items"][0]                                      # what the store keeps: title and URL
    full = launch.with_text(store.conn, ev)
    assert full["items"][0]["text"] == POST and "text" not in ev["items"][0] and full["id"] == "e1"
    assert POST in launch._raw(full) and POST not in launch._raw(ev)
    # an item whose post is gone, or that already has its text, is left as it is
    odd = ev | {"items": [{"source": "x", "url": "https://x.test/none", "title": "t"}, {"source": "x", "url": "https://x.test/e1", "text": "mine"}]}
    assert [it.get("text") for it in launch.with_text(store.conn, odd)["items"]] == ["", "mine"]
    # the same URL through two sources: the item's own source wins, else the longest text
    store.upsert_items([RawItem(source="rss", layer="fact", external_id="r1", url="https://x.test/e1", title="t", text=POST + " More.",
                                published_at=NOW)])
    assert launch.with_text(store.conn, ev)["items"][0]["text"] == POST
    assert launch.with_text(store.conn, ev | {"items": [{"source": "hn", "url": "https://x.test/e1"}]})["items"][0]["text"] == POST + " More."

    seen = []
    reply = {"summary_zh": "s", "who_earns_zh": "w", "evidence": [{"quote": "hit $22k/mo with six people", "source": "x", "note_zh": "n"}],
             "step_hours": [3], "cost_items": [], "skills": ["video"]}
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(llm, "_call", lambda material, **k: seen.append(material) or json.dumps(reply, ensure_ascii=False))
    assert launch.write_due_briefs(store, es, 50) == 1 and POST in seen[0]
    brief = launch.Launch(store).brief("e1")
    # a quote from the body of the post now checks out (it could only ever match a title before)
    assert [e["quote"] for e in brief["evidence"]] == ["hit $22k/mo with six people"] and brief["evidence_dropped"] == 0
    assert store.conn.execute("SELECT v FROM launch_briefs").fetchone()[0] == launch.BRIEF_VERSION == 4


def _brief_judge(monkeypatch, seen):
    reply = {"summary_zh": "s", "who_earns_zh": "w", "evidence": [], "step_hours": [3, 5, 2], "cost_items": [], "skills": ["video"]}
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(llm, "_call", lambda material, **k: seen.append(material) or json.dumps(reply, ensure_ascii=False))


def _set_steps(es, eid, ideas, **more):
    es.set_llm(eid, es.get_llm(eid) | {"bridge_ideas_zh": ideas} | more)


def test_a_brief_is_rewritten_when_its_lead_gets_new_next_steps_whatever_the_score(db, monkeypatch):
    from firstsignal import lookup
    store, es = db
    monkeypatch.setenv("SERPER_API_KEY", "k")
    monkeypatch.setenv("FS_SERPER_DAILY", "0")                               # no search budget: rewrites must not need one
    monkeypatch.setattr(lookup, "search_for_brief", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not search")))
    for eid in ("moved", "sunk", "same", "red", "nobrief"):
        _lead(store, es, eid, total=70.0, v=llm.VERDICT_VERSION, when=NOW)
        _set_steps(es, eid, ["先做 A", "再做 B"])
    seen = []
    _brief_judge(monkeypatch, seen)
    monkeypatch.setenv("FS_SERPER_DAILY", "80")
    monkeypatch.setattr(lookup, "search_for_brief", lambda v, allow, client=None: {
        "queries": ["q"], "calls": {"serper": 1, "tavily": 0},
        "results": [{"title": "pricing", "url": "https://p.test", "site": "p.test", "via": "Google", "snippet": "Plan is $20/mo"}]})
    assert launch.write_due_briefs(store, es, 50) == 5 and launch.write_due_briefs(store, es, 50) == 0
    lx = launch.Launch(store)
    steps = lambda eid: [s["step_zh"] for s in launch.steps_of(lx.brief(eid))]  # noqa: E731
    assert steps("moved") == ["先做 A", "再做 B"]
    monkeypatch.setenv("FS_SERPER_DAILY", "0")
    monkeypatch.setattr(lookup, "search_for_brief", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not search")))

    # the judge looked again: new next steps on two leads, one of which also fell under the line
    _set_steps(es, "moved", ["改做 C", "再做 D", "最后 E"])
    _set_steps(es, "sunk", ["只做 F"])
    _set_steps(es, "red", ["别做 G"], checks={"red_line": "是"})
    for eid in ("sunk", "same", "nobrief"):
        store.conn.execute("UPDATE events SET score=30 WHERE id=?", (eid,))
    store.conn.execute("DELETE FROM launch_briefs WHERE event_id='nobrief'")
    store.conn.commit()
    before = dict(store.conn.execute("SELECT event_id, data FROM launch_briefs"))
    seen.clear()
    assert launch.write_due_briefs(store, es, 50) == 2 and len(seen) == 2
    assert steps("moved") == ["改做 C", "再做 D", "最后 E"] and [s["hours"] for s in launch.steps_of(lx.brief("moved"))] == [3, 5, 2]
    assert steps("sunk") == ["只做 F"]                                        # below the line, but its page still shows the brief
    assert all("Plan is $20/mo" in m for m in seen)                           # the kept search results were read again …
    assert lx.brief("moved")["lookup"]["sources"][0]["snippet"] == "Plan is $20/mo"   # … and are kept for the next rewrite
    after = dict(store.conn.execute("SELECT event_id, data FROM launch_briefs"))
    assert after["same"] == before["same"] and after["red"] == before["red"] and "nobrief" not in after
    assert launch.lead(lx, es, es.get_event("moved"), None)["brief"]["steps_stale"] is False
    assert launch.write_due_briefs(store, es, 50) == 0                        # settled: nothing is rewritten twice


def test_reblend_recomputes_current_verdicts_without_the_model(db, monkeypatch):
    store, es = db
    _lead(store, es, "cur", total=70.0, v=llm.VERDICT_VERSION)
    _lead(store, es, "old", total=70.0)                                      # older prompt: needs the judge, left alone
    row = store.conn.execute("SELECT breakdown_json, llm_json FROM events WHERE id='cur'").fetchone()
    bd = ScoreBreakdown.model_validate_json(row["breakdown_json"])
    bd.components["rule"] = 40.0
    v = json.loads(row["llm_json"]) | {"checks": {"kind": "独立产品赚钱", "paid": "自述", "stage": "刚起步", "traction": "起量快",
                                                   "copyable": "能照做", "novelty": "新玩法", "gap": "B 没人做",
                                                   "cn_supply": "没看到", "red_line": "否", "strength": "5"}}
    store.conn.execute("UPDATE events SET breakdown_json=?, llm_json=? WHERE id='cur'", (bd.model_dump_json(), json.dumps(v)))
    store.conn.commit()
    monkeypatch.setattr(llm, "_call", lambda *a, **k: pytest.fail("no model call"))
    assert pipeline.reblend_stored(store, now=NOW) == {"seen": 2, "done": 1, "changed": 1}
    ev = es.get_event("cur")
    assert ev["llm"]["opportunity_score"] == 50 + 4 + 6 + 10 + 6 + 8 + 5 and ev["score"] == 89 - 1.5   # rule 40 → −1.5
    assert es.get_event("old")["score"] == 70.0
