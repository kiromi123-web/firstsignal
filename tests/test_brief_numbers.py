"""Brief numbers (v3). The model is shown the judgement's 「下一步」 (the one action list a page shows) and gives
hours per entry and the things to pay for; the brief keeps its own copy of that list. Money is the cost items
added up here, hours are the entries added up, days come from the user's own weekly hours. Nothing is a total
written by the model; old briefs are relabelled when read, not rewritten."""

import json

import pytest
from fastapi.testclient import TestClient

from firstsignal import launch, llm, lookup
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.storage import Store
from firstsignal.web.app import create_app
from tests.test_launch import BRIEF_REPLY, VERDICT, _event, _save

# what the model was given: one source post and two search results
DOCS = [
    {"site": "x", "url": "https://x.test/e1", "text": "Pocket says it sold 600K+ devices and hit $200M run rate. The device is $149."},
    {"site": "soundboost.ai", "url": "https://www.soundboost.ai/pricing", "text": "Soundboost Pricing\nPro is $9.99 per month, or $1,200 per year for teams"},
    {"site": "知乎", "url": "", "text": "AI母带处理 收费标准\n每首 ¥15，包月 99元/月"},
]
# a brief as v1 / v2 stored it: three totals written by the model for steps of its own, no cost items
OLD = {"summary_zh": "旧版简报", "who_earns_zh": "有人", "cost_zh": "买一台样机，大约 300 元",
       "first_steps": [{"step_zh": "发一条内容", "hours": 3}, {"step_zh": "挂闲鱼预售", "hours": 5}],
       "budget_cny": 300, "hours_per_week": 10, "days_to_first_test": 7, "skills": ["writing"], "price_checked": None}
NO_TIME = {"steps": 0, "hours": 0, "steps_without_hours": 0, "basis": "old_brief", "lightest": None, "hours_per_week": None,
           "days": None}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.delenv("FS_USD_CNY", raising=False)
    monkeypatch.delenv("FS_BRIEF_REWRITE_BELOW", raising=False)
    store = Store(str(tmp_path / "t.db"))
    yield store, EventStore(store)
    store.close()


def _money(items, cost_zh="", docs=DOCS, n=3, **more):
    return launch._money({"cost_items": items, "cost_zh": cost_zh} | more, docs, n)


def _v3(*hours, items=()):
    """A v3 brief with one 「下一步」 entry per number of hours."""
    return {"skills": [], "steps_basis": "judgement", "budget_basis": "items", "cost_items": list(items),
            "first_steps": [{"step_zh": f"第 {n} 种做法", "hours": h} for n, h in enumerate(hours, 1)]}


def _store_old(lx, eid, v, data=OLD):
    lx.conn.execute("INSERT OR REPLACE INTO launch_briefs (event_id, data, n_items, v, created_at) VALUES (?,?,?,?,?)",
                    (eid, json.dumps(data, ensure_ascii=False), 1, v, "2026-12-10T00:00:00+00:00"))
    lx.conn.commit()


def test_cost_items_are_added_up_here_and_dollars_converted_at_one_rate(monkeypatch):
    monkeypatch.delenv("FS_USD_CNY", raising=False)
    items = [{"step": 1, "item_zh": "域名一年", "amount": 60, "currency": "CNY", "source": "估计"},
             {"step": 2, "item_zh": "Pro 会员 1 个月", "amount": 9.99, "currency": "USD", "source": "soundboost.ai"},
             {"step": 2, "item_zh": "样机", "amount": "1,200", "currency": "usd", "source": "估计"}]
    m = _money(items, budget_cny=99999)                      # a total from the model is ignored
    assert launch.DEFAULT_USD_CNY == 7.2 and m["usd_cny"] == 7.2
    assert [c["amount_cny"] for c in m["cost_items"]] == [60, 72, 8640]   # 9.99 × 7.2 = 71.9 → 72; 1200 × 7.2
    assert m["budget_cny"] == 60 + 72 + 8640 == sum(c["amount_cny"] for c in m["cost_items"])
    assert m["budget_sourced_cny"] + m["budget_estimated_cny"] == m["budget_cny"] and m["budget_basis"] == "items"
    assert [c["amount"] for c in m["cost_items"]] == [60, 9.99, 1200] and m["cost_items"][2]["currency"] == "USD"
    monkeypatch.setenv("FS_USD_CNY", "7")
    assert launch.usd_cny() == 7.0 and _money(items)["budget_cny"] == 60 + 70 + 8400
    for bad in ("abc", "0", "-3", "0.14", "nan", "inf", ""):   # unusable → the named default, never a crash
        monkeypatch.setenv("FS_USD_CNY", bad)
        assert launch.usd_cny() == launch.DEFAULT_USD_CNY


def test_each_cost_item_belongs_to_one_entry_of_the_next_steps():
    items = [{"step": 2, "item_zh": "会员", "amount": 20, "currency": "CNY"}, {"step": "3", "item_zh": "域名", "amount": 60, "currency": "CNY"},
             {"step": 7, "item_zh": "快递", "amount": 10, "currency": "CNY"}, {"item_zh": "名片", "amount": 5, "currency": "CNY"}]
    assert [c["step"] for c in _money(items)["cost_items"]] == [2, 3, None, None]      # no such entry / not said
    assert [c["step"] for c in _money(items, n=1)["cost_items"]] == [1, 1, 1, 1]       # one entry: it can only be that one
    assert [c["step"] for c in _money(items, n=0)["cost_items"]] == [None] * 4
    served = launch.shown(_v3(4, 6, 0) | _money(items))
    assert [(s["cost_cny"], s["cost_estimated_cny"], s["cost_unpriced"]) for s in served["first_steps"]] == [(0, 0, 0), (20, 20, 0), (60, 60, 0)]
    assert served["budget_cny"] == 95                                                  # the two unplaced items still count


def test_an_item_is_sourced_only_when_its_amount_is_written_in_the_material():
    def one(amount, currency, source=""):
        return _money([{"step": 1, "item_zh": "某项", "amount": amount, "currency": currency, "source": source}])["cost_items"][0]

    hit = one(9.99, "USD")
    assert hit["sourced"] is True and hit["source"] == "soundboost.ai" and hit["source_url"] == "https://www.soundboost.ai/pricing"
    assert one(1200, "USD")["sourced"] is True                        # "$1,200" in the page
    zh = one(99, "CNY", "知乎")
    assert zh["sourced"] is True and zh["source"] == "知乎" and zh["source_url"] == ""
    assert one(149, "USD")["source"] == "x"                            # from the source post itself
    # not in the material → an estimate, whatever source the model names
    assert one(19.99, "USD", "soundboost.ai") == {"step": 1, "item_zh": "某项", "amount": 19.99, "currency": "USD", "amount_cny": 144,
                                                  "sourced": False, "source": "", "source_url": ""}
    assert one(9.99, "CNY")["sourced"] is False                        # right digits, wrong currency
    assert one(9, "USD")["sourced"] is False and one(99, "USD")["sourced"] is False   # part of a number is not the number
    assert one(200, "USD")["sourced"] is False                         # "$200M" is two hundred million
    assert one(600, "CNY")["sourced"] is False                         # "600K+ devices" is not a price
    m = _money([{"step": 1, "item_zh": "会员", "amount": 9.99, "currency": "USD", "source": "soundboost.ai"},
                {"step": 1, "item_zh": "按次处理", "amount": 15, "currency": "CNY", "source": "知乎"},
                {"step": 2, "item_zh": "样机", "amount": 800, "currency": "CNY", "source": "估计"}])
    assert (m["budget_sourced_cny"], m["budget_estimated_cny"], m["budget_cny"]) == (72 + 15, 800, 887)
    # the same amount on two pages: the one the model named wins, otherwise the first
    two = [{"site": "a.test", "url": "https://a.test", "text": "只要 ¥30"}, {"site": "b.test", "url": "https://b.test", "text": "30 元一个月"}]
    named = launch._money({"cost_items": [{"item_zh": "会员", "amount": 30, "currency": "CNY", "source": "B.test"}]}, two)
    assert named["cost_items"][0]["source"] == "b.test"
    assert launch._money({"cost_items": [{"item_zh": "会员", "amount": 30, "currency": "CNY"}]}, two)["cost_items"][0]["source"] == "a.test"


def test_nothing_to_pay_is_an_explicit_zero_and_not_the_same_as_unknown():
    free = _money([])
    assert free["budget_cny"] == 0 and free["budget_basis"] == "items" and free["cost_items"] == []
    assert (free["budget_sourced_cny"], free["budget_estimated_cny"]) == (0, 0)
    assert _money([{"item_zh": "注册账号", "amount": 0, "currency": "CNY"}])["budget_cny"] == 0   # a free thing is not a cost
    for missing in (None, "不用花钱", 300, {"item_zh": "域名"}):          # no list at all → unknown, never 0
        m = _money(missing)
        assert m["budget_cny"] is None and m["budget_basis"] == "unknown" and m["cost_items"] == []
        assert m["budget_sourced_cny"] is None and m["budget_estimated_cny"] is None
    assert launch._money({}, DOCS)["budget_basis"] == "unknown"           # the field left out
    # an empty list next to a sentence that names a price: the list was left out, not empty
    assert _money([], cost_zh="域名一年大约 60 元")["budget_basis"] == "unknown"
    assert _money([], cost_zh="不用花钱，只花时间")["budget_cny"] == 0
    # things named without a usable amount: listed, never counted as 0
    vague = _money([{"item_zh": "投流", "amount": "看情况", "currency": "CNY"}, "样机", {"item_zh": "会员", "amount": 20, "currency": "EUR"},
                    {"item_zh": "保证金", "amount": -5, "currency": "CNY"}, {"item_zh": "域名", "amount": True, "currency": "CNY"}, 7])
    assert vague["budget_cny"] is None and vague["budget_basis"] == "unknown" and vague["cost_items_unpriced"] == 5
    assert all(c["amount"] is None and c["amount_cny"] is None and not c["sourced"] for c in vague["cost_items"])
    part = _money([{"item_zh": "投流", "amount": None, "currency": "CNY"}, {"item_zh": "域名", "amount": 60, "currency": "CNY"}])
    assert part["budget_cny"] == 60 and part["cost_items_unpriced"] == 1 and part["budget_basis"] == "items"   # a lower bound
    assert len(_money([{"item_zh": f"第 {i} 项", "amount": 1, "currency": "CNY"} for i in range(20)])["cost_items"]) == launch.MAX_COST_ITEMS


def test_hours_are_the_next_step_entries_added_up_and_the_lightest_is_named():
    assert launch.total_hours(_v3(3, 5)) == (8, 0) and launch.lightest(_v3(3, 5)) == (1, 3)
    assert launch.total_hours(_v3(6, 0, 4)) == (10, 1) and launch.lightest(_v3(6, 0, 4)) == (3, 4)   # 0 = not given
    assert launch.lightest(_v3(5, 5)) == (1, 5) and launch.lightest(_v3(0, 0)) is None and launch.lightest(_v3()) is None
    # v1 / v2 briefs estimated a list of their own that no page shows: their hours are not used
    assert launch.total_hours(OLD) == (0, 0) and launch.lightest(OLD) is None and launch.steps_of(OLD) == []
    for odd in (None, {}, {"steps_basis": "judgement"}, {"steps_basis": "judgement", "first_steps": "发一条"},
                {"steps_basis": "judgement", "first_steps": [{"hours": "x"}, {"hours": "inf"}, 4, None]}):
        assert launch.total_hours(odd)[0] == 0 and launch.lightest(odd) is None
    assert launch._step_hours([{"n": 2, "hours": 6}, {"n": 1, "hours": "4"}, {"n": 9, "hours": 5}, {"n": 2, "hours": 50}], 3) == [4, 6, 0]
    assert launch._step_hours([3, "5", True], 3) == [3, 5, 0] and launch._step_hours("很快", 2) == [0, 0]   # bare numbers, in order


def test_days_are_worked_out_from_the_users_weekly_hours_or_not_given():
    brief = _v3(7, 5)
    got = launch.first_test_time(brief, {"hours_per_week": 10})
    assert got == {"steps": 2, "hours": 12, "steps_without_hours": 0, "basis": "profile", "hours_per_week": 10, "days": 9,   # ceil(12 × 7 / 10)
                   "lightest": {"n": 2, "hours": 5, "days": 4}}                                                             # ceil(5 × 7 / 10)
    assert launch.first_test_time(brief, {"hours_per_week": 40})["days"] == 3
    assert launch.first_test_time(_v3(1), {"hours_per_week": 100})["days"] == 1
    none = launch.first_test_time(brief, None)                                # no profile → no day count
    assert none["days"] is None and none["basis"] == "no_profile" and none["hours_per_week"] is None and none["hours"] == 12
    assert none["lightest"] == {"n": 2, "hours": 5, "days": None}
    zero = launch.first_test_time(brief, {"hours_per_week": 0})               # a profile that says 0 hours
    assert zero["days"] is None and zero["basis"] == "no_weekly_hours" and zero["lightest"]["days"] is None
    bare = launch.first_test_time(_v3(0), {"hours_per_week": 10})
    assert bare["days"] is None and bare["basis"] == "no_hours" and bare["steps_without_hours"] == 1
    assert launch.first_test_time(OLD, {"hours_per_week": 10}) == NO_TIME      # old briefs: no hours, so no days either


def test_lead_and_brief_api_give_days_only_to_a_user_with_weekly_hours(db, monkeypatch):
    store, es = db
    ev = _save(es, *_event())
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: json.dumps(BRIEF_REPLY | {"step_hours": [
        {"n": 1, "hours": 6}, {"n": 2, "hours": 4}, {"n": 3, "hours": 10}]}, ensure_ascii=False))
    lx = launch.Launch(store)
    stored = lx.ensure_brief(ev)
    assert "hours_per_week" not in stored and "days_to_first_test" not in stored     # the model is not asked any more
    assert stored["time"] == {"steps": 3, "hours": 20, "steps_without_hours": 0, "basis": "no_profile", "hours_per_week": None,
                              "days": None, "lightest": {"n": 2, "hours": 4, "days": None}}
    alice, bob = {"id": 1}, {"id": 2}
    lx.save_profile(alice, ["writing"], 5, 1000)
    lx.save_profile(bob, [], 0, 0)
    mine = launch.lead(lx, es, ev, alice)["brief"]["time"]
    assert (mine["basis"], mine["hours_per_week"], mine["days"], mine["lightest"]) == ("profile", 5, 28, {"n": 2, "hours": 4, "days": 6})
    assert launch.lead(lx, es, ev, bob)["brief"]["time"]["basis"] == "no_weekly_hours"
    assert launch.lead(lx, es, ev, {"id": 3})["brief"]["time"]["days"] is None
    assert "time" not in json.loads(lx.conn.execute("SELECT data FROM launch_briefs").fetchone()[0])   # worked out when read


def test_brief_api_returns_the_users_days(tmp_path, monkeypatch):
    for k in ("FS_ADMIN_EMAIL", "FS_ADMIN_PASSWORD", "FS_USD_CNY"):
        monkeypatch.delenv(k, raising=False)
    path = str(tmp_path / "api.db")
    store = Store(path)
    _save(EventStore(store), *_event("e1", score=66))
    store.close()
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: json.dumps(BRIEF_REPLY, ensure_ascii=False))
    c = TestClient(create_app(config=Config(db=path, sinks=[]), chat_service=None))
    c.put("/api/launch/profile", json={"skills": [], "hours_per_week": 3, "budget_cny": 0})
    brief = c.post("/api/launch/leads/e1/brief").json()["brief"]
    assert brief["time"]["hours"] == 3 and brief["time"]["days"] == 7 and brief["time"]["steps_without_hours"] == 2
    assert brief["budget_cny"] == 800 and brief["cost_items"][0]["sourced"] is False and brief["budget_basis"] == "items"
    lead = c.get("/api/launch/leads/e1").json()
    assert lead["brief"]["time"] == brief["time"] and lead["brief"]["steps_stale"] is False
    # the page's one list: the brief's copy is the judgement's 「下一步」, word for word
    assert [s["step_zh"] for s in lead["brief"]["first_steps"]] == lead["event"]["next_steps"] == ["a", "b", "c"]


def test_old_briefs_are_relabelled_when_read_not_rewritten(db):
    store, es = db
    ev1, ev2 = _save(es, *_event("v1")), _save(es, *_event("v2"))
    lx = launch.Launch(store)
    _store_old(lx, "v1", 1)
    _store_old(lx, "v2", 2, OLD | {"budget_cny": 0, "cost_zh": "基本不用花钱", "lookup": {"queries": ["q"], "sources": []}})
    _store_old(lx, "bare", 1, {"summary_zh": "旧版"})
    before = lx.conn.execute("SELECT event_id, data, v FROM launch_briefs ORDER BY event_id").fetchall()
    b1, b2 = lx.brief("v1"), lx.briefs(["v1", "v2"])["v2"]
    for b in (b1, b2):
        assert "hours_per_week" not in b and "days_to_first_test" not in b       # no longer served as facts
        assert b["cost_items"] == [] and b["budget_basis"] == "model_estimate" and b["budget_sourced_cny"] == 0
        assert b["time"] == NO_TIME and "steps_basis" not in b                   # their own steps give no page numbers
        assert b["summary_zh"] == "旧版简报" and b["created_at"]
    assert (b1["budget_cny"], b1["budget_estimated_cny"]) == (300, 300)             # kept, as an estimate
    assert b1["cost_zh_checked"] is False and b2["cost_zh_checked"] is None        # "大约 300 元" was never checked
    assert (b2["budget_cny"], b2["budget_estimated_cny"]) == (0, 0)
    bare = lx.brief("bare")                                                         # a brief with almost nothing in it
    assert bare["budget_cny"] is None and bare["budget_basis"] == "unknown" and bare["time"] == NO_TIME
    lx.save_profile({"id": 1}, ["writing"], 4, 100)
    view = launch.lead(lx, es, ev1, {"id": 1})
    assert view["brief"]["time"] == NO_TIME and view["brief"]["budget_basis"] == "model_estimate" and "steps_stale" not in view["brief"]
    assert view["event"]["next_steps"] == ["a", "b", "c"]                           # the list the page shows for an old brief
    assert view["fit"]["reasons"] == [
        {"ok": True, "text": "需要「会写文章/做内容」，你会"},
        {"ok": False, "text": "AI 估计启动要花 300 元左右（没有明细，没核对过），你能拿出 100 元"}]   # nothing about time
    free = launch.lead(lx, es, ev2, {"id": 1})["fit"]["reasons"][-1]
    assert free == {"ok": True, "text": "基本不用花钱就能开始（AI 估计，没核对过）"}
    assert launch.fit({"skills": [], "hours_per_week": 4, "budget_cny": 0}, bare)["reasons"] == []
    listed = [dict(e) for e in (ev1, ev2)]
    launch.annotate(lx, listed, {"id": 1})                                          # feed cards: fit on old briefs
    assert all(e["fit"]["score"] >= 0 for e in listed)
    assert lx.conn.execute("SELECT event_id, data, v FROM launch_briefs ORDER BY event_id").fetchall() == before


def test_fit_is_judged_on_the_lightest_entry_and_says_so():
    me = {"skills": [], "hours_per_week": 10, "budget_cny": 500}
    items = [{"step": 1, "item_zh": "会员", "amount_cny": 144, "sourced": True}, {"step": 2, "item_zh": "样机", "amount_cny": 200, "sourced": False}]
    v3 = _v3(8, 12, items=items)
    ok = launch.fit(me, v3)
    assert ok["score"] == 100 and [r["text"] for r in ok["reasons"]] == [
        "按「下一步」里工时最少的第 1 条算，要干约 8 小时；你每周 10 小时，大约 6 天能干完",
        "这一条要花 144 元，你能拿出 500 元"]                                       # entry 2's 200 yuan is not asked of them
    slow = launch.fit(me, _v3(50, 40, items=items))                              # 40 hours: twice what two weeks hold
    assert slow["score"] == 85 and slow["reasons"] == [
        {"ok": False, "text": "按「下一步」里工时最少的第 2 条算，要干约 40 小时；你每周 10 小时，要 28 天左右，超过 2 周了"},
        {"ok": True, "text": "这一条要花 200 元（都是估计），你能拿出 500 元"}]
    assert launch.fit(me, _v3(8))["reasons"][0]["text"].startswith("按「下一步」这一条算，要干约 8 小时")   # one entry: nothing to pick
    assert launch.fit(me, _v3(8, 0, items=items))["reasons"][0]["text"].startswith("按「下一步」里工时最少的第 1 条算")
    part = items + [{"step": 1, "item_zh": "域名", "amount_cny": 56, "sourced": False}]
    assert launch.fit(me, _v3(8, 12, items=part))["reasons"][1]["text"] == "这一条要花 200 元（其中 56 元是估计），你能拿出 500 元"
    vague = items + [{"step": 1, "item_zh": "投流", "amount_cny": None, "sourced": False}]
    assert launch.fit(me, _v3(8, 12, items=vague))["reasons"][1]["text"].startswith("这一条至少要花 144 元")
    poor = launch.fit(me | {"budget_cny": 72}, v3)
    assert poor["score"] == round(100 - 12.5) and poor["reasons"][1]["ok"] is False
    assert launch.fit(me, _v3(8, 12, items=items[1:]))["reasons"][1] == {"ok": True, "text": "这一条不用先花钱"}
    # an item that names no entry cannot be pinned on one: money is then compared on everything
    loose = launch.fit(me, _v3(8, 12, items=items + [{"step": None, "item_zh": "名片", "amount_cny": 6, "sourced": False}]))
    assert loose["reasons"][1]["text"] == "2 条都做完要花 350 元（其中 206 元是估计），你能拿出 500 元"
    # no hours at all: nothing is said about time, money is everything
    assert [r["text"] for r in launch.fit(me, _v3(0, 0, items=items))["reasons"]] == ["2 条都做完要花 344 元（其中 200 元是估计），你能拿出 500 元"]
    assert launch.fit(me, _v3(0, 0))["reasons"] == [{"ok": True, "text": "不用先花钱就能开始"}]
    # unknown cost: nothing is said about money, and 0 is not assumed
    unknown = launch.fit(me, v3 | {"budget_basis": "unknown", "budget_cny": None})
    assert len(unknown["reasons"]) == 1 and unknown["score"] == 100
    # old briefs: hours_per_week and their own steps are ignored; nothing crashes on odd values
    assert launch.fit(me, {"skills": ["code"], "hours_per_week": 99, "days_to_first_test": 7, "first_steps": OLD["first_steps"]})["reasons"] == [
        {"ok": False, "text": "需要「会写代码」，你没勾这一项"}]
    assert launch.fit(me, {"first_steps": "x", "budget_cny": "abc", "skills": None}) == {"score": 100, "label": "很适合你", "reasons": []}
    assert launch.fit(me, {"steps_basis": "judgement", "budget_basis": "items", "first_steps": [None, 3], "cost_items": "x"})["score"] == 100


def test_cost_sentence_is_checked_against_the_items():
    items = [{"item_zh": "会员", "amount": 9.99, "currency": "USD", "amount_cny": 72}]
    v3 = {"budget_basis": "items", "budget_cny": 72, "cost_items": items}
    assert launch.cost_text_checked(v3 | {"cost_zh": "订一个月会员"}) is None           # no price named
    assert launch.cost_text_checked(v3 | {"cost_zh": "会员 $9.99 一个月，折合 72 元"}) is True
    assert launch.cost_text_checked(v3 | {"cost_zh": "会员一个月大约 150 元"}) is False
    assert launch.cost_text_checked({"cost_zh": "先找 3 个客户问问"}) is None             # a count is not a price


def test_brief_costs_the_judgements_next_steps_and_keeps_its_own_copy(db, monkeypatch):
    p = launch.BRIEF_SYSTEM
    for gone in ("budget_cny", "hours_per_week", "days_to_first_test", "一周内", "first_steps"):
        assert gone not in p
    for kept in ("step_hours", "cost_items", "不要脑补数字、公司、价格和案例", "绝对不要编价格", "合规要求：只给合规的做法",
                 "花钱很少、很快就能做完的验证动作", "不要自己换算成人民币", "不用花钱就写空数组 []", "也不要自己另写一套步骤"):
        assert kept in p
    store, es = db
    todo = ["做一页中文介绍，挂闲鱼卖 ¥88 的上手教程", " 找 3 家录音笔卖家谈代理 ", "写一篇测评"]
    ev = _save(es, *_event(), verdict=VERDICT | {"bridge_ideas_zh": todo})
    ev["lookup"] = {"queries": ["Pocket AI pricing"], "calls": {"serper": 1, "tavily": 0}, "results": [
        {"title": "Pocket pricing", "url": "https://pocket.test/pricing", "site": "pocket.test", "via": "Google", "snippet": "Pocket is $149, Pro plan $19 per month"},
        {"title": "录音笔报价 - 知乎", "url": "https://www.google.com/goto?url=abc", "site": "网站不明", "via": "Google 摘要（原链接被 Google 包装）", "snippet": "国内同类 ¥699"}]}
    reply = BRIEF_REPLY | {
        "cost_zh": "买一台样机，订一个月会员", "budget_cny": 5, "hours_per_week": 10, "days_to_first_test": 7,
        "first_steps": [{"step_zh": "模型把第一条改写了", "hours": 99}],            # a list of its own: not kept
        "step_hours": [{"n": 2, "hours": 6}, {"n": 1, "hours": 4}, {"n": 9, "hours": 5}],
        "cost_items": [{"step": 1, "item_zh": "Pocket 样机", "amount": 149, "currency": "USD", "source": "pocket.test"},
                       {"step": 2, "item_zh": "国内同类样机", "amount": 699, "currency": "CNY", "source": "Google 搜索摘要"},
                       {"step": 2, "item_zh": "快递", "amount": 30, "currency": "CNY", "source": "pocket.test"},
                       {"step": 1, "item_zh": "教程定价", "amount": 88, "currency": "CNY", "source": "下一步清单"}]}
    seen = []
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda material, **k: seen.append(material) or json.dumps(reply, ensure_ascii=False))
    b = launch.write_brief(ev)
    # the model is handed the list, numbered; the brief keeps the judgement's words, not the model's
    assert "下一步清单（研判给的，共 3 条" in seen[0] and "\n2. 找 3 家录音笔卖家谈代理\n3. 写一篇测评" in seen[0]
    assert b["first_steps"] == [{"step_zh": "做一页中文介绍，挂闲鱼卖 ¥88 的上手教程", "hours": 4}, {"step_zh": "找 3 家录音笔卖家谈代理", "hours": 6},
                                {"step_zh": "写一篇测评", "hours": 0}] and b["steps_basis"] == "judgement"
    # amounts are traced to the search result they were copied from; a price in 「下一步」 itself is not a source
    assert [(c["step"], c["sourced"], c["source"], c["source_url"]) for c in b["cost_items"]] == [
        (1, True, "pocket.test", "https://pocket.test/pricing"), (2, True, "Google 搜索摘要", ""), (2, False, "", ""), (1, False, "", "")]
    assert b["budget_cny"] == 1073 + 699 + 30 + 88 and b["budget_sourced_cny"] == 1073 + 699 and b["budget_estimated_cny"] == 118
    assert "hours_per_week" not in b and "days_to_first_test" not in b               # totals from the model are dropped
    served = launch.shown(b)
    assert [(s["hours"], s["cost_cny"], s["cost_estimated_cny"]) for s in served["first_steps"]] == [(4, 1161, 88), (6, 729, 30), (0, 0, 0)]
    assert served["time"]["hours"] == 10 and served["time"]["lightest"] == {"n": 1, "hours": 4, "days": None}
    assert b["lookup"]["sources"][0]["snippet"] == "Pocket is $149, Pro plan $19 per month"   # kept for a later rewrite
    # a lead whose judgement gave no 「下一步」 still gets a brief: no list, no hours, money still added up
    bare = launch.write_brief(_save(es, *_event("e2"), verdict={k: v for k, v in VERDICT.items() if k != "bridge_ideas_zh"}))
    assert "（研判没有给下一步）" in seen[-1] and bare["first_steps"] == [] and launch.shown(bare)["time"]["basis"] == "no_hours"
    assert bare["budget_cny"] == 1073 + 699 + 30 + 88 and all(c["step"] is None for c in bare["cost_items"])


def test_brief_keeps_showing_the_list_it_was_costed_against_after_a_new_judgement(db, monkeypatch):
    store, es = db
    ev = _save(es, *_event())
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: json.dumps(BRIEF_REPLY, ensure_ascii=False))
    lx = launch.Launch(store)
    lx.ensure_brief(ev)
    assert launch.lead(lx, es, ev, None)["brief"]["steps_stale"] is False
    es.set_llm(ev["id"], VERDICT | {"bridge_ideas_zh": ["a", "b 改过了", "c"]})         # the lead grew and was judged again
    view = launch.lead(lx, es, es.get_event(ev["id"]), None)
    assert view["event"]["next_steps"] == ["a", "b 改过了", "c"] and view["brief"]["steps_stale"] is True
    assert [(s["step_zh"], s["hours"]) for s in view["brief"]["first_steps"]] == [("a", 3), ("b", 0), ("c", 0)]   # its own copy


def test_old_briefs_are_rewritten_while_search_budget_lasts(db, monkeypatch):
    store, es = db
    for k in lookup.KEYS.values():
        monkeypatch.setenv(k, "test-key")
    for eid in ("new1", "v1old", "v2old"):
        ev, bd = _event(eid, score=70)
        _save(es, ev, bd, dict(VERDICT, zh_search_terms=["Pocket AI"], xianyu_keywords_zh=["AI 录音笔"]))
    lx = launch.Launch(store)
    _store_old(lx, "v1old", 1)
    _store_old(lx, "v2old", 2)
    searched = []

    def fake_search(verdict, allow, client=None):
        searched.append(allow)
        return {"queries": ["AI 录音笔 价格"], "calls": {"serper": allow["serper"], "tavily": 0}, "results": []}
    monkeypatch.setattr(lookup, "search_for_brief", fake_search)
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda *a, **k: json.dumps(BRIEF_REPLY, ensure_ascii=False))
    version = lambda eid: lx.conn.execute("SELECT v FROM launch_briefs WHERE event_id=?", (eid,)).fetchone()[0]  # noqa: E731
    now = launch.BRIEF_VERSION
    assert now == 4 and launch.BRIEF_SHOWN_FROM == 1 and launch.rewrite_below() == now   # every older brief is due
    # FS_BRIEF_REWRITE_BELOW can hold a version back: here the v2 brief (its search results were not kept) is left alone
    monkeypatch.setenv("FS_BRIEF_REWRITE_BELOW", "2")
    assert launch.write_due_briefs(store, es, 50) == 2 and len(searched) == 2
    assert (version("new1"), version("v1old"), version("v2old")) == (now, now, 2)
    assert lx.brief("v2old")["summary_zh"] == "旧版简报" and lx.brief("v1old")["budget_basis"] == "items"
    spent = lookup.DAILY["serper"] - lookup.budget_left(store, "serper")
    assert spent == 4
    assert launch.write_due_briefs(store, es, 50) == 0 and len(searched) == 2          # nothing is queued again
    # by default it is rewritten too: one look-up, still inside the daily cap
    monkeypatch.delenv("FS_BRIEF_REWRITE_BELOW")
    assert launch.write_due_briefs(store, es, 50) == 1 and version("v2old") == now and len(searched) == 3
    monkeypatch.setenv("FS_SERPER_DAILY", "6")                                         # the cap is now used up
    _store_old(lx, "v2old", 2)
    assert launch.write_due_briefs(store, es, 50) == 0 and version("v2old") == 2 and len(searched) == 3   # waits for tomorrow
    for odd, want in (("99", now), ("0", 1), ("x", now), ("", now)):
        monkeypatch.setenv("FS_BRIEF_REWRITE_BELOW", odd)
        assert launch.rewrite_below() == want


def test_a_rewrite_reads_the_search_results_kept_in_the_old_brief_instead_of_searching(db, monkeypatch):
    store, es = db
    for k in lookup.KEYS.values():
        monkeypatch.setenv(k, "test-key")
    monkeypatch.setenv("FS_SERPER_DAILY", "0")                                         # no search budget at all today
    monkeypatch.setenv("FS_TAVILY_DAILY", "0")
    for eid in ("kept", "bare"):
        ev, bd = _event(eid, score=70)
        _save(es, ev, bd, dict(VERDICT, zh_search_terms=["Pocket AI"]))
    lx = launch.Launch(store)
    look = {"queries": ["Pocket AI pricing"], "sources": [{"title": "Pocket pricing", "url": "https://pocket.test/pricing", "site": "pocket.test",
                                                           "via": "Google", "snippet": "Pocket is $149"}]}
    _store_old(lx, "kept", 1, OLD | {"lookup": look})       # an old brief that kept its snippets (v3 on does)
    _store_old(lx, "bare", 1, OLD | {"lookup": {"queries": ["q"], "sources": [{"title": "t", "url": "https://t.test", "site": "t.test", "via": "Google"}]}})
    monkeypatch.setattr(lookup, "search_for_brief", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not search")))
    seen = []
    reply = BRIEF_REPLY | {"cost_items": [{"step": 1, "item_zh": "样机", "amount": 149, "currency": "USD", "source": "pocket.test"}]}
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda material, **k: seen.append(material) or json.dumps(reply, ensure_ascii=False))
    assert launch.write_due_briefs(store, es, 50) == 1 and len(seen) == 1 and "Pocket is $149" in seen[0]
    b = lx.brief("kept")
    assert b["cost_items"][0]["sourced"] is True and b["budget_sourced_cny"] == 1073 and b["lookup"]["sources"][0]["snippet"] == "Pocket is $149"
    assert lx.brief("bare")["summary_zh"] == "旧版简报"       # no snippets kept and no budget: waits, as before
    assert lookup.budget_left(store, "serper") == 0 and store.conn.execute(
        "SELECT COUNT(*) FROM metric_snapshots WHERE metric='calls'").fetchone()[0] == 0     # nothing was spent
