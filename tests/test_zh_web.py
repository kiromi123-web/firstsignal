"""博查 web check (2026-12-18): real-mention counting, daily budget, saturation rule, reuse, stage, look-backs."""

from datetime import datetime, timedelta, timezone

import httpx

from firstsignal import launch, pipeline, zh_check
from firstsignal.cluster import cluster
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.storage import Store

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)


def _client(web_rows, v2ex_total=0, seen=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if "bochaai" in req.url.host:
            if seen is not None:
                seen.append(req)
            return httpx.Response(200, json={"code": 200, "data": {"webPages": {"totalEstimatedMatches": 1163936,
                                                                                "value": web_rows}}})
        hits = [{"_source": {"id": 1, "title": "x", "created": "2026-12-10T08:00:00"}}] if v2ex_total else []
        return httpx.Response(200, json={"total": v2ex_total, "hits": hits})
    return httpx.Client(transport=httpx.MockTransport(handler))


ROWS = [
    {"name": "GPT-6.3 Astra 中转站推荐", "snippet": "…", "siteName": "掘金", "url": "https://j.test/1", "datePublished": "2026-12-17T10:00:00+08:00"},
    {"name": "Astra 上手", "snippet": "GPT 6.3 的中转价格", "siteName": "IT之家", "url": "https://i.test/2", "datePublished": "2026-11-25T10:00:00+08:00"},
    {"name": "OpenAI 发布会", "snippet": "新模型很强", "siteName": "网易", "url": "https://n.test/3", "datePublished": "2026-12-16T10:00:00+08:00"},
]


def test_web_check_counts_real_mentions_not_the_engine_estimate(monkeypatch):
    seen = []
    w = zh_check.web_check("GPT-6.3 Astra 中转", _client(ROWS, seen=seen), "k", NOW)
    assert w["results"] == 3 and w["hits"] == 2 and w["hits_7d"] == 1  # 1.16M "total" ignored
    assert w["sites"] == ["掘金", "IT之家"] and w["first_seen"].startswith("2026-11-25")
    body = seen[0].read().decode()
    assert '"count":50' in body and "2026-11-18..2026-12-18" in body and seen[0].headers["authorization"] == "Bearer k"


def test_check_adds_web_for_first_term_within_daily_budget(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "z.db"))
    monkeypatch.setenv("BOCHA_API_KEY", "k")
    monkeypatch.setenv("FS_BOCHA_DAILY", "2")
    seen = []
    res = zh_check.check(["GPT-6.3 Astra 中转", "Astra"], client=_client(ROWS, 5, seen), store=store, now=NOW)
    assert res["total"] == 5 and res["web"]["term"] == "GPT-6.3 Astra 中转" and len(seen) == 1  # one paid call per lead
    assert "全网中文" in zh_check.describe(res, NOW - timedelta(days=3))
    zh_check.check(["a"], client=_client(ROWS, 1, seen), store=store, now=NOW)
    third = zh_check.check(["b"], client=_client(ROWS, 1, seen), store=store, now=NOW)
    assert len(seen) == 2 and "web" not in third and zh_check.web_used(store, NOW) == 2  # budget spent: V2EX only
    assert "web" in zh_check.check(["c"], client=_client(ROWS, 1, seen), store=store, now=NOW + timedelta(days=1))
    monkeypatch.delenv("BOCHA_API_KEY")
    assert "web" not in zh_check.check(["d"], client=_client(ROWS, 1, seen), store=store, now=NOW + timedelta(days=2))


def _scored(title="Wonderful AI hits $100M ARR"):
    ev = cluster([RawItem(source="x", layer="primary", external_id="1", url="https://x.com/a/1", title=title,
                          published_at=NOW, fetched_at=NOW)])[0]
    return ev, Lens.load().score(ev, now=NOW)


def _run(extra, prev=None):
    ev, bd = _scored()
    bd.total = 70.0
    extras = {ev.id: extra}
    pipeline._zh_diffusion([(ev, bd)], extras, 60, None, prev, NOW)
    return bd, extras[ev.id]


def test_web_count_decides_saturation_over_v2ex_collisions(monkeypatch):
    web = lambda hits: {"backend": "博查", "term": "Wonderful AI", "hits": hits, "results": 43}
    # 816 V2EX "hits" but no Chinese page names it → a collision, no penalty
    bd, _ = _run({"zh_check": {"term": "Wonderful", "total": 816, "web": web(0)}})
    assert "zh_saturated" not in bd.penalties and any("同词误撞" in r for r in bd.reasons)
    bd, _ = _run({"zh_check": {"term": "Wonderful", "total": 3, "web": web(12)}})
    assert bd.penalties["zh_saturated"] == -10 and bd.total == 60.0
    bd, _ = _run({"zh_check": {"term": "Wonderful", "total": 3, "web": web(4)}})
    assert "zh_saturated" not in bd.penalties and any("开始扩散" in r for r in bd.reasons)
    # without a web result the V2EX rule is unchanged
    bd, _ = _run({"zh_check": {"term": "Wonderful", "total": 25}})
    assert bd.penalties["zh_saturated"] == -10


def test_rejudged_lead_reuses_a_fresh_check_instead_of_paying_again(monkeypatch):
    calls = []
    monkeypatch.setattr(zh_check, "check", lambda terms, **kw: calls.append(terms) or {"term": "t", "total": 0})
    fresh = {"term": "t", "total": 0, "checked_at": (NOW - timedelta(hours=3)).isoformat(), "web": {"term": "t", "hits": 0}}
    _, extra = _run({"zh_search_terms": ["t"]}, prev={"ID": fresh})  # keyed by another event → not reused
    assert calls == [["t"]]
    ev, _ = _scored()
    _, extra = _run({"zh_search_terms": ["t"]}, prev={ev.id: fresh})
    assert calls == [["t"]] and extra["zh_check"] is fresh
    stale = dict(fresh, checked_at=(NOW - timedelta(hours=30)).isoformat())
    _run({"zh_search_terms": ["t"]}, prev={ev.id: stale})
    assert len(calls) == 2


def test_stage_uses_web_pages_and_discounts_v2ex_collisions():
    v = lambda total, hits: {"zh_check": {"term": "x", "total": total, **({"web": {"hits": hits}} if hits is not None else {})}}
    assert launch.stage(v(50, 0), relevance="相关")["key"] == "early"       # V2EX collision, 0 web pages
    assert launch.stage(v(50, None), relevance="相关")["key"] == "crowded"   # old behaviour without web
    assert launch.stage(v(0, 12))["key"] == "crowded"
    s = launch.stage(v(0, 4))
    assert s["key"] == "selling" and "博查" in s["why"] and "4 篇" in s["why"]
    assert launch.stage(v(0, 1))["key"] == "early"


def test_look_back_repeats_the_first_web_term(tmp_path):
    from firstsignal.eventstore import EventStore
    st = Store(str(tmp_path / "l.db"))
    es = EventStore(st)
    ev, bd = _scored("Soundboost hits $45k MRR")
    ev.first_seen = NOW - timedelta(days=4)
    bd.total = 70.0
    es.save_events([(ev, bd)], "barrier_gap", NOW)
    es.set_llm(ev.id, {"headline_zh": "h", "zh_search_terms": ["Soundboost"],
                       "zh_check": {"term": "Soundboost", "total": 0, "web": {"term": "Soundboost 母带", "hits": 0}}})
    asked = []

    def checker(terms, store=None, web_term=None):
        asked.append((terms, web_term))
        return {"term": terms[0], "total": 1, "web": {"term": web_term, "hits": 5, "examples": [{"title": "t"}]}}

    assert launch.run_due_reviews(st, es, 50, now=NOW, checker=checker) == 1
    assert asked == [(["Soundboost"], "Soundboost 母带")]
    (r,) = launch.Launch(st).reviews(ev.id)
    assert r["then"]["web_hits"] == 0 and r["now"]["web_hits"] == 5 and r["web_term"] == "Soundboost 母带"
    assert r["now"]["stage"] == "已有人在做"
