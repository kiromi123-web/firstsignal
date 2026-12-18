"""Launch layer: stage, fit, briefs (with quote checking), projects, look-back reviews, tools, API."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from firstsignal import launch, llm
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.models import Event, RawItem, ScoreBreakdown
from firstsignal.storage import Store
from firstsignal.web.app import create_app

NOW = datetime.now(timezone.utc)
VERDICT = {"opportunity_score": 62, "headline_zh": "一款 AI 录音笔自称卖出 60 万台", "one_liner_zh": "自称年化收入 2 亿美元",
           "what_zh": "AI 录音硬件", "barrier_desc_zh": "国内没有同款", "claim_status": "自述未核实", "risk_zh": "硬件供应链",
           "bridge_ideas_zh": ["a", "b", "c"], "zh_search_terms": ["Pocket AI"],
           "checks": {"paid": "自述", "cn_supply": "没看到", "red_line": "否"}, "zh_check": {"term": "Pocket AI", "total": 0}}
BRIEF_REPLY = {
    "summary_zh": "做一款中文版 AI 录音笔的配套服务", "who_earns_zh": "Pocket 自称卖出 60 万台",
    "evidence": [{"quote": "sold 600K+ AI note-taking devices", "source": "x", "note_zh": "销量说法"},
                 {"quote": "this sentence is not in the material at all", "source": "x", "note_zh": "编的"}],
    "cn_status_zh": "V2EX 上 0 条帖子", "price_zh": "材料里没有价格数据，可以搜「AI 录音笔」",
    # hours and money are given for the judgement's 「下一步」 (VERDICT["bridge_ideas_zh"]), not for steps of its own
    "step_hours": [{"n": 1, "hours": 3}], "first_steps": [{"step_zh": "模型自己另写的步骤", "hours": 99}],
    "cost_zh": "买一台样机", "cost_items": [{"step": 1, "item_zh": "一台样机", "amount": 800, "currency": "CNY", "source": "估计"}],
    "skills": ["writing", "video", "juggling"], "difficulty": 2, "window_zh": "材料不足以判断",
    "quit_if_zh": "两周没人问", "fit_zh": "会做内容的人", "risk_zh": "平台条款",
}


def _event(eid="e1", score=62.0, days_old=0.5, llm_json=None, board="tech", hits=None):
    it = RawItem(source="x", layer="money", external_id=eid, url=f"https://x.test/{eid}",
                 title="Pocket says it sold 600K+ AI note-taking devices",
                 text="Pocket says it sold 600K+ AI note-taking devices and hit $200M run rate.",
                 published_at=NOW - timedelta(days=days_old), metrics={"board": board})
    ev = Event(id=eid, canonical_key=f"k:{eid}", title=it.title, items=[it], first_seen=it.published_at,
               first_source="x", board=board)
    return ev, ScoreBreakdown(total=score, barrier_type="复刻差", hits=hits or {})


@pytest.fixture
def db(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    es = EventStore(store)
    yield store, es
    store.close()


def _save(es, ev, bd, verdict=VERDICT):
    es.save_events([(ev, bd)], "barrier_gap", NOW)
    if verdict is not None:
        es.set_llm(ev.id, dict(verdict))
    return es.get_event(ev.id)


def test_stage_follows_observed_supply_and_post_counts():
    assert launch.stage(None)["key"] == "unknown"
    assert launch.stage({"checks": {"cn_supply": "没看到"}, "zh_check": {"total": 0}})["key"] == "early"
    assert launch.stage({"checks": {"cn_supply": "有一些"}})["key"] == "selling"
    assert launch.stage({"checks": {"cn_supply": "很多"}, "zh_check": {"total": 0}})["key"] == "crowded"
    later = {"checks": {"cn_supply": "没看到"}}
    assert launch.stage(later, review_total=25, relevance="相关")["key"] == "crowded"  # a later look wins
    assert launch.stage(later, review_total=25)["key"] == "early"  # …but 25 hits nobody read prove nothing
    assert "V2EX" in launch.stage({"zh_check": {"total": 2}})["why"]
    # a keyword search often finds off-topic posts: a middling count only counts once someone read the hits
    five = {"checks": {"cn_supply": "没看到"}, "zh_check": {"total": 5}}
    assert launch.stage(five)["key"] == "early" and launch.stage(five, relevance="相关")["key"] == "selling"
    many = {"checks": {"cn_supply": "没看到"}, "zh_check": {"total": 40}}
    off = launch.stage(many, relevance="不相关")
    assert launch.stage(many, relevance="相关")["key"] == "crowded" and launch.stage(many)["key"] == "early"
    assert off["key"] == "early" and "无关" in off["why"]
    # growth on the same term is a signal even when the term is fuzzy
    grown = launch.stage(five, review_total=9, grew=4)
    assert grown["key"] == "selling" and "多了 4 条" in grown["why"] and launch.stage(five, review_total=6, grew=1)["key"] == "early"


def test_fit_is_arithmetic_on_skills_time_money():
    # 「下一步」 has two entries; the fit is judged on the one with the fewest hours: entry 2, 20 hours, 1000 yuan
    brief = {"skills": ["code", "writing"], "steps_basis": "judgement", "budget_basis": "items",
             "first_steps": [{"step_zh": "做演示", "hours": 30}, {"step_zh": "找人试", "hours": 20}],
             "cost_items": [{"step": 1, "item_zh": "服务器", "amount_cny": 5000, "sourced": False},
                            {"step": 2, "item_zh": "会员", "amount_cny": 600, "sourced": True},
                            {"step": 2, "item_zh": "样机", "amount_cny": 400, "sourced": False}]}
    assert launch.fit(None, brief) is None and launch.fit({"skills": []}, None) is None
    good = launch.fit({"skills": ["code", "writing"], "hours_per_week": 12, "budget_cny": 2000}, brief)
    assert good["score"] == 100 and good["label"] == "很适合你" and all(r["ok"] for r in good["reasons"])
    # 20 hours at 12 a week: ceil(20 × 7 / 12) = 12 days, inside the two weeks that count as a fit
    assert good["reasons"][2]["text"] == "按「下一步」里工时最少的第 2 条算，要干约 20 小时；你每周 12 小时，大约 12 天能干完"
    assert good["reasons"][3]["text"] == "这一条要花 1000 元（其中 400 元是估计），你能拿出 2000 元"
    # 5 hours a week covers 10 of the 20 hours in two weeks → half of the 30-point time penalty
    half = launch.fit({"skills": ["code"], "hours_per_week": 5, "budget_cny": 1000}, brief)
    assert half["score"] == round(100 - 22.5 - 15) and [r["ok"] for r in half["reasons"]] == [True, False, False, True]
    assert "要 28 天左右，超过 2 周了" in half["reasons"][2]["text"]
    none = launch.fit({"skills": [], "hours_per_week": 0, "budget_cny": 0}, brief)
    assert none["score"] == 0 and none["label"] == "不太适合" and "0 小时" in none["reasons"][2]["text"]
    assert launch.fit({"skills": []}, {"skills": [], "budget_cny": 0})["reasons"][0]["text"].startswith("基本不用花钱")


def test_brief_is_cleaned_and_invented_quotes_are_marked(db, monkeypatch):
    store, es = db
    ev = _save(es, *_event())
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: "```json\n" + json.dumps(BRIEF_REPLY, ensure_ascii=False) + "\n```")
    lx = launch.Launch(store)
    brief = lx.ensure_brief(ev)
    # the made-up quote is not shown at all, only counted
    assert [e["quote"] for e in brief["evidence"]] == ["sold 600K+ AI note-taking devices"] and brief["evidence_dropped"] == 1
    assert brief["cn_hits_relevant"] == "看不出"                          # the model did not say → not assumed
    ours = launch._clean_brief(BRIEF_REPLY | {"evidence": [{"quote": "自称年化收入 2 亿美元", "source": "研判"}],
                                              "cn_hits_relevant": "不相关"}, launch._raw(ev))
    # our own analysis is not a source
    assert ours["evidence"] == [] and ours["evidence_dropped"] == 1 and ours["cn_hits_relevant"] == "不相关"
    assert brief["skills"] == ["writing", "video"] and brief["skill_labels"] == ["会写文章/做内容", "会剪视频"]
    # the steps are the judgement's 「下一步」 word for word, with the model's hours; its own steps are not kept
    assert [(s["step_zh"], s["hours"], s["cost_cny"]) for s in brief["first_steps"]] == [("a", 3, 800), ("b", 0, 0), ("c", 0, 0)]
    assert brief["steps_basis"] == "judgement"
    assert brief["budget_cny"] == 800 and brief["budget_estimated_cny"] == 800 and brief["created_at"]
    monkeypatch.setattr(llm, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reuse the stored brief")))
    assert lx.ensure_brief(ev)["summary_zh"] == brief["summary_zh"]


def test_unusable_or_missing_model_gives_a_clear_error(db, monkeypatch):
    store, es = db
    ev = _save(es, *_event())
    lx = launch.Launch(store)
    monkeypatch.setattr(llm, "configured", lambda: False)
    with pytest.raises(launch.LaunchError) as e:
        lx.ensure_brief(ev)
    assert e.value.status == 502
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: '{"summary_zh": "只有一句"}')
    with pytest.raises(launch.LaunchError):
        lx.ensure_brief(ev)
    assert lx.brief(ev["id"]) is None
    raw = _save(es, *_event("e0"), verdict=None)
    with pytest.raises(launch.LaunchError) as e:
        lx.ensure_brief(raw)
    assert "还没经过研判" in str(e.value)


def test_red_line_and_market_boards_get_no_brief_or_tools(db, monkeypatch):
    store, es = db
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call the model")))
    lx = launch.Launch(store)
    red = _save(es, *_event("r1"), verdict=VERDICT | {"checks": {"red_line": "是", "cn_supply": "很多"}})
    flagged = _save(es, *_event("r2", hits={"risk_flagged": ["代充"]}))
    zero = _save(es, *_event("r3"), verdict=VERDICT | {"opportunity_score": 0})
    stock = _save(es, *_event("r4", board="stocks"))
    for ev in (red, flagged, zero, stock):
        assert launch.blocked_reason(ev)
        with pytest.raises(launch.LaunchError) as e:
            lx.ensure_brief(ev)
        assert e.value.status == 409
        with pytest.raises(launch.LaunchError):
            lx.make_tool(None, ev, "xianyu")
        view = launch.lead(lx, es, ev, None)
        assert view["brief_status"] == "blocked" and view["tools_allowed"] is False and view["blocked_reason"]
    with pytest.raises(launch.LaunchError):
        lx.add_project(None, stock, es)


def test_projects_are_per_user_and_survive_a_missing_event(db):
    store, es = db
    ev = _save(es, *_event())
    lx = launch.Launch(store)
    alice, bob = {"id": 1}, {"id": 2}
    p = lx.add_project(alice, ev, es)
    assert p["title"] == VERDICT["headline_zh"] and p["status"] == "todo" and p["score_then"] == 62.0 and p["event_exists"]
    assert lx.add_project(alice, ev, es)["id"] == p["id"]            # saving twice keeps one project
    assert lx.projects(bob, es) == [] and lx.project_for(bob, ev["id"], es) is None
    upd = lx.update_project(alice, p["id"], es, status="won", note="卖出第一单", income_cny=300)
    assert (upd["status"], upd["note"], upd["income_cny"]) == ("won", "卖出第一单", 300)
    assert lx.update_project(alice, p["id"], es, income_cny=None)["income_cny"] is None
    with pytest.raises(launch.LaunchError):
        lx.update_project(alice, p["id"], es, status="rich")
    with pytest.raises(launch.LaunchError) as e:
        lx.update_project(bob, p["id"], es, note="not mine")
    assert e.value.status == 404 and not lx.remove_project(bob, p["id"])
    assert lx.saved_counts([ev["id"]]) == {ev["id"]: {"saved": 1, "won": 1}}      # status is still 已出单
    lx.update_project(alice, p["id"], es, status="dropped")
    assert lx.saved_counts([ev["id"]]) == {ev["id"]: {"saved": 1, "won": 0}}
    store.conn.execute("DELETE FROM events WHERE id=?", (ev["id"],)); store.conn.commit()
    gone = lx.projects(alice, es)[0]
    assert gone["event_exists"] is False and gone["score_now"] is None and gone["title"] == VERDICT["headline_zh"]
    assert lx.remove_project(alice, p["id"]) and lx.projects(alice, es) == []


def test_look_back_reviews_run_at_checkpoints_and_record_then_vs_now(db):
    store, es = db
    fresh = _save(es, *_event("new", days_old=1))
    old = _save(es, *_event("old", days_old=3.2))
    older = _save(es, *_event("older", days_old=9))
    low = _save(es, *_event("low", score=20.0, days_old=9))
    calls = []

    def checker(terms, **kw):
        calls.append(terms)
        return {"term": terms[0], "total": 12, "examples": [{"title": "有人在卖了", "url": "https://v2ex.com/t/1"}]}

    assert launch.run_due_reviews(store, es, 50, now=NOW, checker=checker) == 2
    lx = launch.Launch(store)
    assert lx.reviews(fresh["id"]) == [] and lx.reviews(low["id"]) == [] and calls == [["Pocket AI"], ["Pocket AI"]]
    r3 = lx.reviews(old["id"])[0]
    assert r3["day"] == 3 and r3["then"] == {"v2ex_total": 0, "stage": "刚冒头", "web_hits": None} and r3["now"] == {"v2ex_total": 12, "stage": "已有人在做", "web_hits": None}
    assert r3["verdict"] == "已有人跟进" and r3["examples"][0]["title"] == "有人在卖了"
    assert [r["day"] for r in lx.reviews(older["id"])] == [7]       # found late: only the checkpoint it has reached
    assert launch.run_due_reviews(store, es, 50, now=NOW, checker=checker) == 0     # nothing new is due
    # five days on, two leads reach a new checkpoint — but the search is down: tried, nothing recorded, retried later
    assert launch.run_due_reviews(store, es, 50, now=NOW + timedelta(days=5), checker=lambda t, **kw: None) == 2
    assert [r["day"] for r in lx.reviews(old["id"])] == [3] and lx.reviews(fresh["id"]) == []
    lx.add_project({"id": 1}, low, es)                                               # a saved lead is tracked whatever its score
    assert launch.run_due_reviews(store, es, 50, now=NOW, checker=checker) == 1 and lx.reviews(low["id"])[0]["day"] == 7
    t = launch.track(lx, es)
    assert t["summary"] == {"reviewed": 3, "still_open": 0, "followed": 3, "crowded": 0, "baseline_only": 0}
    row = next(r for r in t["rows"] if r["event_id"] == low["id"])
    assert row["saved"] == 1 and row["title"] == VERDICT["headline_zh"]
    assert launch.lead_stage(lx, old)["key"] == "selling"            # the stage now reflects the later count


def test_look_back_compares_the_same_search_term_or_only_records_a_baseline(db):
    store, es = db
    with_base = _save(es, *_event("a", days_old=3.5), verdict=VERDICT | {"zh_search_terms": ["Pocket AI", "录音笔"]})
    no_base = _save(es, *_event("b", days_old=3.5),
                    verdict={k: v for k, v in VERDICT.items() if k != "zh_check"} | {"zh_search_terms": ["Pocket AI", "录音笔"]})
    asked = []

    def checker(terms, **kw):  # like zh_check.check: of several terms the one with the most hits wins
        asked.append(list(terms))
        totals = {"Pocket AI": 2, "录音笔": 57}
        best = max(terms, key=lambda t: totals[t])
        return {"term": best, "total": totals[best], "examples": []}

    assert launch.run_due_reviews(store, es, 50, now=NOW, checker=checker) == 2
    lx = launch.Launch(store)
    a, b = lx.reviews(with_base["id"])[0], lx.reviews(no_base["id"])[0]
    # a baseline exists (0 posts for "Pocket AI") → only that term is searched again; "录音笔" with 57 hits is not compared
    assert ["Pocket AI"] in asked and a["term"] == "Pocket AI" and a["comparable"] and a["grew"] == 2
    assert a["then"]["v2ex_total"] == 0 and a["now"]["v2ex_total"] == 2 and a["verdict"] == "窗口还开着"
    # no earlier count → nothing to compare: record the baseline, give no verdict, and do not call it crowded
    assert b["term"] == "录音笔" and not b["comparable"] and b["grew"] is None and b["then"]["v2ex_total"] is None
    assert b["verdict"] == launch.BASELINE_ONLY and b["now"]["v2ex_total"] == 57
    t = launch.track(lx, es)["summary"]
    assert t["reviewed"] == 2 and t["still_open"] == 1 and t["crowded"] == 0 and t["baseline_only"] == 1
    # four days later the lead without a verdict-time count is compared against its own first look, same term
    asked.clear()
    assert launch.run_due_reviews(store, es, 50, now=NOW + timedelta(days=4), checker=checker) == 2
    b7 = lx.reviews(no_base["id"])[-1]
    assert b7["day"] == 7 and ["录音笔"] in asked and b7["comparable"] and b7["grew"] == 0 and b7["then"]["v2ex_total"] == 57


def test_picks_skip_blocked_and_crowded_leads(db):
    store, es = db
    _save(es, *_event("top", score=70))
    _save(es, *_event("red", score=90), verdict=VERDICT | {"checks": {"red_line": "是"}})
    _save(es, *_event("full", score=80), verdict=VERDICT | {"checks": {"cn_supply": "很多"}})
    _save(es, *_event("stale", score=85, days_old=20))
    _save(es, *_event("weak", score=30))
    got = launch.picks(launch.Launch(store), es, None, days=7, limit=3, min_score=50)
    assert [p["event"]["id"] for p in got] == ["top"] and got[0]["stage"]["key"] == "early" and got[0]["brief_status"] == "none"
    # 「下一步」 travels with the lead: the judgement's own ideas (the 本周精选 page has no other place to get them)
    assert got[0]["event"]["next_steps"] == ["a", "b", "c"]


def test_next_steps_come_from_the_judgement_and_tolerate_odd_shapes():
    ev = {"id": "e", "title": "t"}
    assert launch.event_brief(ev)["next_steps"] == []
    assert launch.event_brief(ev | {"llm": {"bridge_ideas_zh": "只有一条"}})["next_steps"] == ["只有一条"]
    assert launch.event_brief(ev | {"llm": {"bridge_ideas_zh": [" 一 ", "", None, {"x": 1}, "二", "三", "四"]}})["next_steps"] == ["一", "二", "三"]
    assert launch.event_brief(ev | {"llm": {"bridge_ideas_zh": {"a": 1}}})["next_steps"] == []


def test_pipeline_jobs_write_briefs_in_parallel_and_skip_blocked(db, monkeypatch):
    store, es = db
    for i in range(5):
        _save(es, *_event(f"c{i}", score=60 + i))
    _save(es, *_event("blocked", score=95), verdict=VERDICT | {"checks": {"red_line": "是"}})
    _save(es, *_event("low", score=10))
    monkeypatch.setattr(llm, "configured", lambda: True)
    seen = []
    monkeypatch.setattr(llm, "_call", lambda material, **k: seen.append(material) or json.dumps(BRIEF_REPLY, ensure_ascii=False))
    assert launch.write_due_briefs(store, es, 50, limit=4) == 4 and len(seen) == 4
    assert launch.write_due_briefs(store, es, 50, limit=4) == 1                      # the remaining one; nothing is redone
    assert launch.write_due_briefs(store, es, 50) == 0 and len(seen) == 5
    lx = launch.Launch(store)
    assert lx.brief("blocked") is None and lx.brief("low") is None and "中文社区检索结果" in seen[0]


def test_api_end_to_end(tmp_path, monkeypatch):
    for k in ("FS_ADMIN_EMAIL", "FS_ADMIN_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    path = str(tmp_path / "api.db")
    store = Store(path)
    es = EventStore(store)
    _save(es, *_event("e1", score=66))
    _save(es, *_event("s1", board="stocks"))
    store.close()
    monkeypatch.setattr(llm, "configured", lambda: True)
    replies = {"brief": json.dumps(BRIEF_REPLY, ensure_ascii=False)}
    monkeypatch.setattr(llm, "_call", lambda material, system=None, **k: replies["brief"] if system == launch.BRIEF_SYSTEM else "标题\n\n正文")
    c = TestClient(create_app(config=Config(db=path, sinks=[]), chat_service=None))

    assert c.get("/api/launch/profile").json()["profile"] is None
    prof = c.put("/api/launch/profile", json={"skills": ["writing", "nope"], "hours_per_week": 12, "budget_cny": 1000}).json()
    assert prof["profile"]["skills"] == ["writing"] and {"id": "code", "label": "会写代码"} in prof["skill_options"]

    lead = c.get("/api/launch/leads/e1").json()
    assert lead["brief_status"] == "none" and lead["fit"] is None and lead["stage"]["label"] == "刚冒头" and lead["project"] is None
    brief = c.post("/api/launch/leads/e1/brief").json()["brief"]
    assert len(brief["evidence"]) == 1 and brief["evidence"][0]["verified"] is True and brief["evidence_dropped"] == 1
    lead = c.get("/api/launch/leads/e1").json()
    assert lead["brief_status"] == "ready" and lead["fit"]["score"] == round(100 - 22.5)   # missing 1 of 2 skills

    ev = c.get("/api/events/e1").json()
    assert ev["stage"]["key"] == "early" and ev["fit"]["label"] == "可以试试"
    listed = c.get("/api/events?board=tech").json()["events"][0]
    assert listed["stage"]["key"] == "early" and listed["fit"]["score"] == lead["fit"]["score"]
    assert "stage" not in c.get("/api/events?board=stocks").json()["events"][0]

    tool = c.post("/api/launch/leads/e1/tools", json={"kind": "xianyu"}).json()
    assert tool["text"] == "标题\n\n正文" and c.get("/api/launch/leads/e1").json()["tools"]["xianyu"]["text"] == tool["text"]
    assert c.post("/api/launch/leads/e1/tools", json={"kind": "spam"}).status_code == 400
    assert c.post("/api/launch/leads/s1/brief").status_code == 409 and c.get("/api/launch/leads/nope").status_code == 404

    p = c.post("/api/projects", json={"event_id": "e1"}).json()
    assert p["status"] == "todo" and c.get("/api/launch/leads/e1").json()["project"]["id"] == p["id"]
    assert c.patch(f"/api/projects/{p['id']}", json={"status": "doing", "note": "试试"}).json()["status"] == "doing"
    body = c.get("/api/projects").json()
    assert len(body["projects"]) == 1 and body["statuses"][0] == {"id": "todo", "label": "想做"}
    assert c.post("/api/projects", json={"event_id": "s1"}).status_code == 400

    picks = c.get("/api/launch/picks").json()
    assert [x["event"]["id"] for x in picks["picks"]] == ["e1"] and picks["picks"][0]["project"]["id"] == p["id"]
    assert c.get("/api/launch/track").json() == {"summary": {"reviewed": 0, "still_open": 0, "followed": 0, "crowded": 0,
                                                                     "baseline_only": 0}, "rows": []}
    assert c.delete(f"/api/projects/{p['id']}").json() == {"ok": True} and c.delete(f"/api/projects/{p['id']}").status_code == 404
