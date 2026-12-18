"""Paid look-ups (2026-12-18): Serper / Tavily for brief prices, SerpApi Google Trends, daily caps, brief rewrite."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from firstsignal import launch, llm, lookup
from firstsignal.eventstore import EventStore
from firstsignal.storage import Store
from tests.test_launch import BRIEF_REPLY, VERDICT, _event, _save

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
V = {"zh_search_terms": ["Soundboost", "AI 母带"], "xianyu_keywords_zh": ["AI 母带处理"]}


@pytest.fixture
def db(tmp_path, monkeypatch):
    for k in lookup.KEYS.values():
        monkeypatch.setenv(k, "test-key")
    store = Store(str(tmp_path / "t.db"))
    yield store, EventStore(store)
    store.close()


def _serper_rows(priced=True):
    return [{"title": "AI母带处理 收费标准 - 知乎", "link": "https://www.google.com/goto?url=CAESZgHE",
             "snippet": "每首 ¥15，包月 99元/月" if priced else "效果对比"},
            {"title": "Soundboost Pricing", "link": "https://www.soundboost.ai/pricing",
             "snippet": "Pro is $9.99 per month" if priced else "Plans for everyone"}]


def _client(seen, priced=True, trends=None):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if "serper" in req.url.host:
            return httpx.Response(200, json={"organic": _serper_rows(priced)})
        if "tavily" in req.url.host:
            return httpx.Response(200, json={"results": [{"title": "Soundboost review", "url": "https://r.test/a",
                                                          "raw_content": "Intro text here. It costs $12 a month for the full plan. Nice UI."}]})
        return httpx.Response(200, json=trends if trends is not None else {})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_terms_and_names():
    assert lookup.en_term(V) == "Soundboost" and lookup.zh_term(V) == "AI 母带处理"
    assert lookup.en_term({"zh_search_terms": ["只有中文"]}) is None
    assert lookup.name_like("Skydive ChatGPT") and not lookup.name_like("brand protection agency")
    assert not lookup.name_like(None)


def test_serper_never_credits_google_for_wrapped_links():
    rows = lookup.serper(_client([]), "AI 母带处理 价格", "zh", api_key="k")
    assert rows[0]["site"] == "知乎" and "包装" in rows[0]["via"]   # site read from the title, not "google.com"
    assert rows[1]["site"] == "soundboost.ai" and rows[1]["via"] == "Google"
    assert lookup._title_site("外呼机器人多少钱_百度知道") == "百度知道" and lookup._title_site("没有后缀") == ""
    wrapped = lookup._serper_row({"title": "no suffix here", "link": "https://www.google.com/goto?url=x"})
    assert wrapped["site"] == "网站不明"


def test_search_for_brief_uses_tavily_only_when_no_snippet_has_a_price():
    seen = []
    got = lookup.search_for_brief(V, {"serper": 2, "tavily": 1}, _client(seen))
    assert got["calls"] == {"serper": 2, "tavily": 0} and got["queries"] == ["AI 母带处理 价格", "Soundboost pricing"]
    assert json.loads(seen[0].read())["gl"] == "cn" and json.loads(seen[1].read())["gl"] == "us"
    assert len(got["results"]) == 2   # the same two URLs from both queries, de-duplicated
    seen = []
    got = lookup.search_for_brief(V, {"serper": 2, "tavily": 1}, _client(seen, priced=False))
    assert got["calls"] == {"serper": 2, "tavily": 1}
    tav = [r for r in got["results"] if r["via"] == "Tavily 正文"]
    assert tav and tav[0]["snippet"] == "It costs $12 a month for the full plan."   # only the price sentence
    assert lookup.search_for_brief(V, {"serper": 1, "tavily": 0}, _client([]))["calls"] == {"serper": 1, "tavily": 0}
    assert lookup.search_for_brief(V, {"serper": 0, "tavily": 0}, _client([])) is None


def test_budget_is_daily_and_needs_a_key(db, monkeypatch):
    store, _ = db
    monkeypatch.setenv("FS_SERPER_DAILY", "5")
    assert lookup.budget_left(store, "serper", NOW) == 5
    lookup.record(store, "serper", 3, NOW)
    lookup.record(store, "serper", 1, NOW)
    assert lookup.budget_left(store, "serper", NOW) == 1
    assert lookup.budget_left(store, "serper", NOW + timedelta(days=1)) == 5
    assert lookup.budget_left(None, "serper", NOW) == 0
    monkeypatch.delenv("TAVILY_API_KEY")
    assert lookup.budget_left(store, "tavily", NOW) == 0


def _pts(values, end=NOW):
    return [(end - timedelta(days=len(values) - 1 - i), float(v)) for i, v in enumerate(values)]


def test_summarize_trend_states():
    assert lookup.summarize_trend("x", [])["state"] == "none"
    assert lookup.summarize_trend("x", _pts([0] * 90))["state"] == "none"
    assert lookup.summarize_trend("x", _pts([0] * 80 + [20, 40, 60, 80, 100, 90, 80, 70, 60, 50]))["state"] == "new"
    rising = lookup.summarize_trend("x", _pts([10] * 85 + [30, 50, 70, 90, 100]))
    assert rising["state"] == "rising" and rising["peak"] == f"{NOW:%Y-%m-%d}" and len(rising["weekly"]) == 13
    cooling = lookup.summarize_trend("x", _pts([10] * 40 + [100] + [20] * 49))
    assert cooling["state"] == "cooling" and "20%" in cooling["label"]
    assert lookup.summarize_trend("x", _pts([50, 60] * 45))["state"] == "flat"


def test_trend_no_data_is_an_answer_and_other_errors_raise():
    none = lookup.trend(_client([], trends={"error": "Google Trends hasn't returned any results for this query."}), "Tiny", "k")
    assert none["state"] == "none"
    with pytest.raises(httpx.HTTPError):
        lookup.trend(_client([], trends={"error": "Invalid API key."}), "Tiny", "k")
    tl = [{"timestamp": str(int((NOW - timedelta(days=89 - i)).timestamp())), "values": [{"extracted_value": 10 if i < 85 else 90}]}
          for i in range(90)]
    assert lookup.trend(_client([], trends={"interest_over_time": {"timeline_data": tl}}), "Big", "k")["state"] == "rising"


def test_run_due_trends_caps_skips_and_stores(db, monkeypatch):
    store, es = db
    named = dict(VERDICT, zh_search_terms=["Pocket AI"])
    generic = dict(VERDICT, zh_search_terms=["ai note taking devices"])
    for eid, v in (("a", named), ("b", named), ("c", generic)):
        ev, bd = _event(eid, score=70)
        _save(es, ev, bd, v)
    monkeypatch.setenv("FS_SERPAPI_DAILY", "1")
    seen = []
    c = _client(seen, trends={"error": "Google Trends hasn't returned any results for this query."})
    assert lookup.run_due_trends(store, es, 50, now=NOW, client=c) == 1 and len(seen) == 1
    assert lookup.run_due_trends(store, es, 50, now=NOW, client=c) == 0          # daily cap reached
    later = NOW + timedelta(days=1)
    assert lookup.run_due_trends(store, es, 50, now=later, client=c) == 1         # the other named lead
    assert lookup.run_due_trends(store, es, 50, now=later + timedelta(days=1), client=c) == 0  # generic term: never
    got = [lookup.get_trend(store, e) for e in "abc"]
    assert got[0]["state"] == got[1]["state"] == "none" and got[2] is None
    assert lookup.run_due_trends(store, es, 50, now=NOW + timedelta(days=8), client=c) == 1    # weekly refresh


def test_price_checked():
    assert launch.price_checked("每首 ¥15，包月 99元/月（知乎）", "每首 ¥15，包月 99元/月") is True
    assert launch.price_checked("包月 199元/月", "包月 99元/月") is False
    assert launch.price_checked("$1,200 per year", "only $1200 per year") is True
    assert launch.price_checked("材料里没有价格数据", "") is None


def test_due_briefs_search_first_and_rewrite_old_ones_only_within_budget(db, monkeypatch):
    store, es = db
    for eid in ("new1", "old1", "old2"):
        ev, bd = _event(eid, score=70)
        _save(es, ev, bd, dict(VERDICT, zh_search_terms=["Pocket AI"], xianyu_keywords_zh=["AI 录音笔"]))
    lx = launch.Launch(store)
    for eid in ("old1", "old2"):
        lx.save_brief(eid, {"summary_zh": "旧版"}, 1)
        lx.conn.execute("UPDATE launch_briefs SET v=1 WHERE event_id=?", (eid,))
    lx.conn.commit()
    assert lx.brief("old1")["summary_zh"] == "旧版"        # still shown until rewritten
    monkeypatch.setenv("FS_SERPER_DAILY", "4")
    monkeypatch.setenv("FS_TAVILY_DAILY", "0")
    searched = []

    def fake_search(verdict, allow, client=None):
        searched.append(allow)
        return {"queries": ["AI 录音笔 价格"], "calls": {"serper": allow["serper"], "tavily": 0},
                "results": [{"title": "录音笔报价", "url": "https://p.test/1", "site": "p.test", "via": "Google",
                             "snippet": "Pocket 售价 ¥699"}]}
    monkeypatch.setattr(lookup, "search_for_brief", fake_search)
    reply = dict(BRIEF_REPLY, price_zh="国内同类售价 ¥699（p.test）")
    materials = []
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "_call", lambda material, **k: materials.append(material) or json.dumps(reply, ensure_ascii=False))
    assert launch.write_due_briefs(store, es, 50) == 2      # new lead + one rewrite; the other rewrite waits
    assert searched == [{"serper": 2, "tavily": 0}] * 2 and all("补充检索结果" in m for m in materials)
    b = lx.brief("new1")
    assert b["price_checked"] is True and b["lookup"]["sources"][0]["site"] == "p.test"
    assert lookup.budget_left(store, "serper") == 0
    assert sum(lx.brief(e)["summary_zh"] == "旧版" for e in ("old1", "old2")) == 1
    assert launch.write_due_briefs(store, es, 50) == 0      # no budget: the old one is kept, not rewritten bare


def test_serper_retries_a_429(monkeypatch):
    monkeypatch.setattr(lookup.time, "sleep", lambda s: None)
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(429) if len(n) == 1 else httpx.Response(200, json={"organic": _serper_rows()})
    rows = lookup.serper(httpx.Client(transport=httpx.MockTransport(handler)), "q", "en", api_key="k")
    assert len(n) == 2 and len(rows) == 2
