"""Custom boards (2026-12-18): AI keyword top-up, Brave web+news with caps, new-item counts, 6h interval."""

import json
from datetime import datetime, timedelta, timezone

import httpx

from firstsignal import custom_boards as cb
from firstsignal.accounts import Accounts
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem
from firstsignal.sources import brave
from firstsignal.storage import Store

NOW = datetime.now(timezone.utc)


def _boards(tmp_path):
    st = Store(str(tmp_path / "b.db"))
    return st, EventStore(st), cb.Boards(Accounts(st))


def _ri(src, i, title, hours_ago=1):
    t = NOW - timedelta(hours=hours_ago)
    return RawItem(source=src, layer="discussion", external_id=f"{src}-{i}", url=f"https://{src}.test/{i}",
                   title=title, published_at=t, fetched_at=t)


def test_short_keyword_lists_get_ai_synonyms_once_and_deletions_stick(tmp_path):
    st, _, bs = _boards(tmp_path)
    b = bs.create(None, "AI短漫剧", "", [], ["AI短漫剧"], ["google_news"])
    calls = []

    def suggest(name, desc):
        calls.append(name)
        return {"keywords_zh": ["AI短剧", "AI漫剧", "AI短漫剧", "动态漫"], "keywords_en": ["AI micro drama", "AI short drama", "AI anime series", "x"]}

    b = cb.ensure_keywords(b, bs, suggest)
    assert b["keywords_zh"] == ["AI短漫剧", "AI短剧", "AI漫剧"] and b["keywords_en"] == ["AI micro drama", "AI short drama", "AI anime series"]
    assert set(b["auto_keywords"]) == {"AI短剧", "AI漫剧", "AI micro drama", "AI short drama", "AI anime series"}
    # the user deletes two AI keywords → they are gone and nothing is re-added on later runs
    b = bs.update(b["id"], None, keywords_zh=["AI短漫剧"], keywords_en=["AI micro drama"])
    assert b["auto_keywords"] == ["AI micro drama"]
    assert cb.ensure_keywords(b, bs, suggest)["keywords_zh"] == ["AI短漫剧"] and calls == ["AI短漫剧"]
    # typing a new keyword of their own re-arms the top-up (still short of 3 per… total)
    b = bs.update(b["id"], None, keywords_zh=["漫剧出海"], keywords_en=[])
    assert b["auto_kw_at"] is None and b["auto_keywords"] == []
    # boards that already have ≥3 keywords are left alone
    b2 = bs.create(None, "宠物", "", ["pet tech", "pet app"], ["宠物用品"], ["google_news"])
    assert cb.ensure_keywords(b2, bs, suggest)["auto_keywords"] == []


def test_failed_suggestion_is_retried_next_run(tmp_path):
    _, _, bs = _boards(tmp_path)
    b = bs.create(None, "AI短漫剧", "", [], ["AI短漫剧"], ["google_news"])
    b = cb.ensure_keywords(b, bs, lambda n, d: {"keywords_zh": [], "keywords_en": []})
    assert b["auto_kw_at"] is None


def test_migration_turns_brave_on_for_existing_boards(tmp_path):
    st = Store(str(tmp_path / "m.db"))
    acc = Accounts(st)
    with st.conn:
        st.conn.execute("INSERT INTO user_boards (user_id, name, keywords_zh, sources, created_at) VALUES "
                        "(1, 'old', '[\"x\"]', '[\"google_news\", \"local\"]', '2026-12-15T00:00:00+00:00')")
    bs = cb.Boards(acc)
    (b,) = bs.list(None)
    assert b["sources"] == ["google_news", "local", "brave"] and b["auto_keywords"] == []
    assert "brave" in bs.create(None, "new", "", [], ["y"])["sources"]  # default for new boards too


def test_brave_plan_rotates_keywords_and_respects_per_run_cap():
    board = {"keywords_zh": ["a", "b", "c"], "keywords_en": ["d", "e"]}
    p = cb.brave_plan(board, NOW, per_run=4)
    assert len(p) == 4 and {k for k, _, _ in p} <= {"a", "b", "c", "d", "e"} and {kind for *_, kind in p} == {"web", "news"}
    seen = {k for h in range(0, 24, 6) for k, _, _ in cb.brave_plan(board, NOW + timedelta(hours=h), per_run=4)}
    assert seen == {"a", "b", "c", "d", "e"}  # every keyword within a day at 6-hourly runs
    assert cb.brave_plan(board, NOW, per_run=0) == []


def test_collect_uses_brave_counts_requests_and_stops_at_monthly_cap(tmp_path, monkeypatch):
    st, _, bs = _boards(tmp_path)
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    monkeypatch.setenv("FS_CUSTOM_BRAVE_MONTHLY", "6")
    b = bs.create(None, "AI短漫剧", "", ["AI micro drama"], ["AI短漫剧", "AI短剧"], ["brave"])
    sent = []
    fake = {"brave": lambda q, lang, kind: sent.append((q, kind)) or [_ri("brave", f"{q}-{kind}", f"{q} {kind} 新闻")]}
    stats = {}
    items = cb.collect(b, st, NOW - timedelta(hours=30), searchers=fake, now=NOW, stats=stats)
    assert len(sent) == 4 and len(items) == 4 and stats == {"brave": 4, "brave_requests": 4}
    assert cb.brave_used(st, NOW) == 4
    cb.collect(b, st, NOW - timedelta(hours=30), searchers=fake, now=NOW)
    assert len(sent) == 6 and cb.brave_used(st, NOW) == 6  # only 2 left this month
    cb.collect(b, st, NOW - timedelta(hours=30), searchers=fake, now=NOW)
    assert len(sent) == 6
    monkeypatch.delenv("BRAVE_API_KEY")
    assert cb.collect(b, st, NOW - timedelta(hours=30), now=NOW) == []  # no key → Brave skipped, nothing else picked


def test_run_board_reports_new_items_and_tops_up_keywords(tmp_path, monkeypatch):
    st, es, bs = _boards(tmp_path)
    b = bs.create(None, "AI短漫剧", "", [], ["AI短漫剧"], ["google_news", "brave"])
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    day = {"n": 2}
    topics = ["平台分成新规", "爆款制作成本", "海外上线收入", "监管备案通知"]
    fake = {"google_news": lambda q, lang: [_ri("google_news", f"{q}-{i}", f"{q}：{topics[i]}") for i in range(day["n"])],
            "brave": lambda q, lang, kind: [_ri("brave", f"fixed-{kind}", f"行业周报 {kind} 版")]}  # same pages whichever keyword rotates in
    monkeypatch.setattr(cb, "judge", lambda ev, board: None)
    suggest = lambda n, d: {"keywords_zh": ["AI短剧"], "keywords_en": ["AI micro drama"]}
    cb.run_board(b, st, es, bs, now=NOW, searchers=fake, suggest=suggest)
    b = bs.get(b["id"])
    assert b["keywords_zh"] == ["AI短漫剧", "AI短剧"] and b["keywords_en"] == ["AI micro drama"]
    first = b["last_count"]
    assert b["last_new"] == first > 0 and "Brave" in b["last_status"] and "新增" in b["last_status"]
    day["n"] = 3  # one more story on the next run (found under every keyword → one event)
    cb.run_board(b, st, es, bs, now=NOW + timedelta(hours=6), searchers=fake, suggest=suggest)
    b = bs.get(b["id"])
    assert b["last_new"] == 1


def test_default_interval_is_six_hours(tmp_path, monkeypatch):
    monkeypatch.delenv("FS_CUSTOM_INTERVAL_HOURS", raising=False)
    st, es, bs = _boards(tmp_path)
    b = bs.create(None, "x", "", [], ["x"], [])
    with st.conn:
        st.conn.execute("UPDATE user_boards SET last_run_at=? WHERE id=?", ((NOW - timedelta(hours=7)).isoformat(), b["id"]))
    ran = []
    monkeypatch.setattr(cb, "run_board", lambda board, *a, **k: ran.append(board["id"]))
    assert cb.run_due(st, es) == 1 and ran == [b["id"]]
    with st.conn:
        st.conn.execute("UPDATE user_boards SET last_run_at=? WHERE id=?", ((NOW - timedelta(hours=5)).isoformat(), b["id"]))
    assert cb.run_due(st, es) == 0
    monkeypatch.setenv("FS_CUSTOM_INTERVAL_HOURS", "4")
    assert cb.run_due(st, es) == 1


def test_brave_search_parses_web_and_news_with_date_range():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("/news/search"):
            return httpx.Response(200, json={"results": [
                {"title": "AI短剧 <strong>爆发</strong>", "url": "https://news.test/1", "description": "x",
                 "page_age": (NOW - timedelta(hours=3)).isoformat(), "meta_url": {"hostname": "www.news.test"}},
                {"title": "undated", "url": "https://news.test/2"}]})
        return httpx.Response(200, json={"web": {"results": [
            {"title": "old page", "url": "https://web.test/old", "age": "9 days ago"},
            {"title": "AI short drama boom", "url": "https://web.test/1", "age": "2 hours ago"}]}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    since = NOW - timedelta(days=2)
    news = brave.search(client, "k", "AI短剧", "news", since, "zh", now=NOW)
    web = brave.search(client, "k", "AI short drama", "web", since, "en", now=NOW)
    assert [i.title for i in news] == ["AI短剧 爆发"] and news[0].metrics["site"] == "news.test" and news[0].source == "brave"
    assert [i.title for i in web] == ["AI short drama boom"]
    q = dict(seen[0].url.params)
    assert q["search_lang"] == "zh-hans" and q["freshness"] == f"{since:%Y-%m-%d}to{NOW:%Y-%m-%d}"
    assert seen[0].headers["X-Subscription-Token"] == "k" and seen[1].url.path.endswith("/web/search")
