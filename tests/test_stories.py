"""Story merge (stories.py): retellings of one concrete story become one card; different stories never do."""

import json
from datetime import datetime, timedelta, timezone

from firstsignal import stories
from firstsignal.cluster import build_event, cluster
from firstsignal.eventstore import EventStore
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.pipeline import run
from firstsignal.storage import Store

from test_pipeline import FakeSource, ListSink, cfg

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
ALEX = ("Alex Finn joins me to show agentusecases.ai, a directory of AI agent use cases that his GrokBot agent "
        "builds, markets, and improves on its own. It made $1,800 last month and grew a newsletter to about 6,000 "
        "subscribers, and Alex puts his total time on it at 25 minutes a month.")
OTHER = ("Maria Lopez shows toolsfor.dev, a directory of developer tools she curates by hand. It made $1,800 last "
         "month from featured listings, and she spends about two hours a week reviewing submissions and newsletters.")


def it(i, title, text="", source="youtube", hours_ago=2, url=None, **metrics):
    return RawItem(source=source, layer="primary", external_id=str(i), url=url or f"https://e.test/{source}/{i}",
                   title=title, text=text, published_at=NOW - timedelta(hours=hours_ago), fetched_at=NOW, metrics=metrics)


def answer(same_object=True, same_event=True, stage=False, conf=95):
    return json.dumps({"object_a": "agentusecases.ai", "object_b": "agentusecases.ai", "same_object": same_object,
                       "same_event": same_event, "different_stage": stage, "confidence": conf, "story": "s", "reason": "r"})


def test_amounts_compare_across_spellings():
    assert stories.amounts("It made $1,800 last month") == stories.amounts("自称月入 1800 美元") == {"usd:1800"}
    assert stories.amounts("built a $45k MRR app") == stories.amounts("赚了 4.5 万美元") == {"usd:45000"}
    assert stories.amounts("Claude Pro $20/mo, 139 元") == set()  # plan prices are not a story's number
    assert stories.amounts("融资 2 亿元") == {"cny:200000000"}


def _store(*events):
    store = Store(":memory:")
    es = EventStore(store)
    lens = Lens.load()
    scored = []
    for ev in events:
        bd = lens.score(ev, now=NOW)
        scored.append((ev, bd))
    es.save_events(scored, "barrier_gap", NOW)
    for ev in events:
        store.upsert_items(ev.items)
    return store, es


def _ev(item):
    return build_event(item.url.split("//")[1], [item])


def test_retold_story_merges_and_keeps_the_best_verdict():
    a = _ev(it(1, "Does your business get better with AI?", ALEX))
    b = _ev(it(2, "Better cash flowing asset: real estate or micro businesses?", ALEX, hours_ago=1))
    c = _ev(it(3, "Directories are a quiet way to make money", OTHER))  # same amount, other product
    store, es = _store(a, b, c)
    es.set_llm(a.id, {"headline_zh": "智能体自建AI用例目录站，自称月入1800美元", "opportunity_score": 70})
    asked = []

    def call(prompt, **kw):
        asked.append(prompt)
        return answer() if "Maria" not in prompt else answer(same_object=False, same_event=False, conf=97)

    st = stories.Stories(store.conn).run(NOW, call=call)
    assert st["confirmed"] == 1 and st["merged"] == 1
    visible = {e["id"]: e for e in es.list_events(board="tech")}
    assert a.id in visible and b.id not in visible and c.id in visible
    assert len(visible[a.id]["items"]) == 2 and visible[a.id]["llm"]["headline_zh"].startswith("智能体")
    assert es.get_event(b.id)["merged_into"] == a.id
    assert stories.Stories(store.conn).links() == {b.canonical_key: a.canonical_key}
    # every answer is cached: a second pass asks nothing
    n = len(asked)
    assert stories.Stories(store.conn).run(NOW, call=call)["asked"] == 0 and len(asked) == n


def test_different_products_same_category_and_amount_stay_apart():
    a = _ev(it(1, "My agent runs a directory of AI use cases on its own", ALEX))
    c = _ev(it(3, "A hand-curated list of dev tools now pays for my coffee", OTHER))
    fa, fc = (stories.fingerprint(r, {e.items[0].url: e.items[0].text for e in (a, c)}) for r in
              _store(a, c)[0].conn.execute("SELECT id, canonical_key, title, score, items_json, llm_json, first_seen FROM events ORDER BY title"))
    assert stories.signals(fa, fc) == []  # same amount, no shared name / site / text: not even asked


def test_judge_must_say_same_object_same_event_and_not_another_stage():
    a = _ev(it(1, "联想小新 14/15 元气版发布：AMD R5 216 处理器，5299/5699 元", "联想小新 14 元气版 12 月 16 日开启预约" * 4, "cn_tech_news"))
    b = _ev(it(2, "联想小新 14/15 元气版笔记本开售：AMD R5 216 处理器，5299/5699 元", "联想小新 14 元气版 12 月 20 日开售" * 4, "cn_tech_news"))
    store, es = _store(a, b)
    st = stories.Stories(store.conn).run(NOW, call=lambda p, **kw: answer(stage=True, conf=90))
    assert st["candidates"] == 1 and st["confirmed"] == 0 and len(es.list_events(board="tech")) == 2
    store2, es2 = _store(a, b)
    assert stories.Stories(store2.conn).run(NOW, call=lambda p, **kw: answer(conf=80))["confirmed"] == 0  # below 85


def test_vendor_names_are_not_a_shared_entity():
    a = _ev(it(1, "OpenAI launches Skydive for Windows", "OpenAI Skydive now runs on Windows for $200 Pro users", "x"))
    b = _ev(it(2, "OpenAI cuts ChatGPT Plus quotas", "OpenAI merged the quotas of ChatGPT and Codex", "x"))
    store, _ = _store(a, b)
    assert stories.Stories(store.conn).run(NOW, call=lambda p, **kw: answer())["candidates"] == 0


def test_cluster_unions_story_links_under_the_anchor_key_but_never_into_a_topic():
    x, y = it(1, "Does your business get better with AI?", ALEX), it(2, "Better cash flowing asset?", ALEX)
    t1, t2 = it(3, "Claude 又开始封号了", source="x"), it(4, "Anthropic 风控收紧，又被封了", source="x")
    kx, ky, kt = "e.test/youtube/1", "e.test/youtube/2", "e.test/x/3"
    evs = cluster([x, y, t1, t2], story={kx: ky, kt: ky})
    by = {e.canonical_key: e for e in evs}
    assert len(by[ky].items) == 2 and kx not in by  # anchor key → anchor id → its verdict
    assert len(by["topic:claude-ban"].items) == 2


def test_rekeyed_post_hides_its_old_event_and_a_stricter_topic_releases_posts(tmp_path):
    store = Store(str(tmp_path / "r.db"))
    es = EventStore(store)
    lens = Lens.load()
    hn = it(1, "Can an agent live for itself? It made $45k", source="hackernews", hours_ago=5,
            url="https://news.ycombinator.com/item?id=1", linked_url="https://blog.test/agent")
    old = cluster([hn])[0]
    es.save_events([(old, lens.score(old, now=NOW))], "barrier_gap", NOW)
    hn2 = hn.model_copy(update={"metrics": {"linked_url": "https://www.youtube.com/watch?v=abc"}})
    new = cluster([hn2])[0]
    assert new.id != old.id
    es.save_events([(new, lens.score(new, now=NOW))], "barrier_gap", NOW)
    assert es.mark_merged([new], "tech", since=NOW - timedelta(days=8)) == 1
    assert [e["id"] for e in es.list_events(board="tech")] == [new.id]
    # an event hidden under a topic card that no longer holds its post comes back
    kimi = it(9, "Kimi 新模型又在 Claude 基准面前栽跟头", source="x")
    single = cluster([kimi])[0]
    es.save_events([(single, lens.score(single, now=NOW))], "barrier_gap", NOW)
    topic = cluster([it(3, "Claude 又开始封号了", source="x"), it(4, "Anthropic 风控收紧，又被封了", source="x")])[0]
    es.save_events([(topic, lens.score(topic, now=NOW))], "barrier_gap", NOW)
    store.conn.execute("UPDATE events SET merged_into=? WHERE id=?", (topic.id, single.id))
    store.conn.commit()
    es.mark_merged([topic], "tech", since=NOW - timedelta(days=8))
    assert es.get_event(single.id)["merged_into"] is None


def test_pipeline_judges_pairs_and_the_next_run_builds_one_card(monkeypatch):
    from firstsignal import llm, zh_check
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(llm, "enrich", lambda ev, bd, client=None: {
        "opportunity_score": 60, "barrier_type": "复刻差", "one_liner_zh": "a", "barrier_desc_zh": "b",
        "bridge_ideas_zh": ["c"], "risk_zh": "d", "headline_zh": f"目录站月入1800美元 {ev.id}"})
    monkeypatch.setattr(zh_check, "check", lambda terms, client=None, **kw: None)
    pairs = []

    def call(prompt, **kw):
        if not prompt.startswith("下面两条情报"):
            return "{}"  # other callers (launch next steps): nothing to say
        pairs.append(prompt)
        return answer()
    monkeypatch.setattr(llm, "_call", call)
    store, sink = Store(), ListSink()
    src = [FakeSource("youtube", [it(1, "Does your business get better with AI?", ALEX, hours_ago=5),
                                  it(2, "Better cash flowing asset: real estate or micro businesses?", ALEX, hours_ago=3)])]
    first = run(cfg(), since=timedelta(hours=48), sources=src, sinks=[sink], store=store, now=NOW)
    assert first["story_merge"]["confirmed"] == 1 and len(pairs) == 1
    es = EventStore(store)
    cards = es.list_events(board="tech")
    assert len(cards) == 1 and len(cards[0]["items"]) == 2
    anchor = cards[0]["id"]
    second = run(cfg(), since=timedelta(hours=48), sources=src, sinks=[sink], store=store, now=NOW + timedelta(hours=1))
    cards = es.list_events(board="tech")
    assert [c["id"] for c in cards] == [anchor] and len(cards[0]["items"]) == 2
    assert second["story_merge"]["asked"] == 0 and len(pairs) == 1  # nothing asked twice
    assert cards[0]["llm"]["headline_zh"].endswith(anchor)  # the anchor's own verdict, kept
