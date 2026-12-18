"""Event keys and topic keys (2026-12-18): query-string ids, GPT/Codex normalisation, person names, feed folds."""

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from firstsignal.cluster import build_event, cluster
from firstsignal.eventstore import EventStore
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.normalize import canonical_key
from firstsignal.storage import Store
from firstsignal.topics import fold_key, topic_of, topics_in
from firstsignal.web.queries import annotate_folds

NOW = datetime.now(timezone.utc)


def it(i, title, source="reddit_arctic", url=None, **metrics):
    return RawItem(source=source, layer="discussion", external_id=str(i), url=url or f"https://e.test/{source}/{i}",
                   title=title, text="", published_at=NOW - timedelta(minutes=i), fetched_at=NOW, metrics=metrics)


def test_query_ids_keep_pages_apart():
    assert canonical_key("https://www.youtube.com/watch?v=abc&t=10") == "youtube.com/watch?v=abc"
    assert canonical_key("https://www.youtube.com/watch?v=abc") != canonical_key("https://youtube.com/watch?v=xyz")
    assert canonical_key("https://m.baidu.com/s?word=a&sa=fyb_news") != canonical_key("https://m.baidu.com/s?word=b&sa=fyb_news")
    assert canonical_key("https://cninfo.com.cn/new/disclosure/detail?stockCode=1&announcementId=9") \
        == "cninfo.com.cn/new/disclosure/detail?announcementid=9".replace("announcementid", "announcementId")
    # parameters that do not name the page still merge
    assert canonical_key("https://apps.apple.com/us/app/x/id1?uo=2") == canonical_key("https://apps.apple.com/us/app/x/id1")
    # an HN post linking a video joins the video's own event
    assert canonical_key("https://news.ycombinator.com/item?id=5", "https://youtube.com/watch?v=abc") == "youtube.com/watch?v=abc"


def test_youtube_videos_no_longer_collapse_into_one_kling_topic():
    items = [it(1, "JetBrains interviews Andreas Kling about Ladybird [video]", "hackernews",
                "https://news.ycombinator.com/item?id=1", linked_url="https://www.youtube.com/watch?v=k1"),
             it(2, "Why Do These Sea Urchins Wear Hats? [video]", "hackernews",
                "https://news.ycombinator.com/item?id=2", linked_url="https://www.youtube.com/watch?v=k2"),
             it(3, "Very Normal Video", "youtube", "https://www.youtube.com/watch?v=k3")]
    evs = cluster(items)
    assert len(evs) == 3 and not any(e.canonical_key.startswith("topic:") for e in evs)


def test_person_named_kling_is_not_kling_ai():
    assert topics_in("JetBrains interviews Andreas Kling about Ladybird [video]") == set()
    assert topics_in("Martin Kling on leadership") == set()
    assert topics_in("Kling AI 国际版付费用户暴涨") == {"kling"}
    assert topics_in("Try Kling 4.5 now") == {"kling-4.5"}
    assert topics_in("Klaus Kling makes an AI video with Kling") == {"kling"}  # context: about AI video


def test_gpt_astra_spellings_and_codex_context():
    for t in ("GPT Astra 6.3 is about to shake up the gaming industry", "Astra 6.3 built a procedural universe",
              "让 Codex Astra 6.3 ultra 来修头发", "本次实验使用 Codex 中的 GPT-6.3 Astra Ultra", "6.3 astra is wild"):
        assert topic_of(t) == "gpt-6.3-astra", t
    assert topic_of("GPT-6.3-Codex is out") == "gpt-6.3"  # coding build of the 6.3 release
    assert topic_of("Google Project Astra demo") is None  # bare Astra needs a GPT-like version
    # the Codex app on its own stays its own product
    assert topic_of("codex 额度怎么消耗这么快") == "codex"
    assert topic_of("ChatGPT/Codex 用量刚重置了") is None


def test_unversioned_astra_joins_the_dominant_version_only():
    items = [it(i, f"GPT-6.3 Astra post {i}") for i in range(8)] + [it(20, "ChatGPT Astra wrote my song"),
                                                                    it(21, "Is GPT Astra good at video?")]
    keys = {e.canonical_key: len(e.items) for e in cluster(items)}
    assert keys == {"topic:gpt-6.3-astra": 10}
    # with two comparable versions the bare name stays apart
    items = [it(i, f"GPT-6.3 Astra post {i}") for i in range(3)] + [it(10 + i, f"GPT-6.2 Astra run {i}") for i in range(3)] \
        + [it(20, "ChatGPT Astra wrote my song"), it(21, "Is GPT Astra good at video?")]
    assert "topic:gpt-astra" in {e.canonical_key for e in cluster(items)}


def test_codex_and_gpt_stay_separate_events_but_fold_by_vendor(tmp_path):
    items = [it(i, f"GPT-6.3 Astra demo {i}") for i in range(3)] + [it(10 + i, f"Codex usage limits again {i}") for i in range(3)] \
        + [it(20 + i, f"Gemini 4 Neon trick {i}") for i in range(2)] + [it(30 + i, f"DeepSeek V4.1 速度 {i}") for i in range(2)]
    evs = cluster(items)
    topics = {e.canonical_key for e in evs if e.canonical_key.startswith("topic:")}
    assert {"topic:gpt-6.3-astra", "topic:codex", "topic:gemini-4-neon"} <= topics
    lens = Lens.load()
    store = Store(str(tmp_path / "f.db"))
    es = EventStore(store)
    es.save_events([(e, lens.score(e, now=NOW)) for e in evs], "barrier_gap", NOW)
    rows = es.list_events(board="tech")
    annotate_folds(store, rows)
    fold = {r["canonical_key"]: r.get("fold") for r in rows if r["canonical_key"].startswith("topic:")}
    assert fold["topic:gpt-6.3-astra"] == fold["topic:codex"] == "OpenAI" and fold["topic:gemini-4-neon"] == "Google"
    assert fold["topic:deepseek-v4.1"] is None  # not region-locked → never folded
    assert all(r["last_seen"] for r in rows if r["canonical_key"].startswith("topic:"))
    assert fold_key("skydive", {"vendor": "OpenAI", "region_locked": True}) == "OpenAI"
    assert fold_key("legacy", {"vendor": None, "region_locked": False}) is None


def test_repair_script_drops_collapsed_and_polluted_events(tmp_path):
    db = str(tmp_path / "r.db")
    store = Store(db)
    es = EventStore(store)
    lens = Lens.load()
    old = NOW - timedelta(days=5)
    titles = ["JetBrains interviews Andreas Kling", "Kling 4.5 + GPT 6.3 Astra 动漫"] + [f"Talk number {i} [video]" for i in range(12)]
    vids = [RawItem(source="hackernews", layer="discussion", external_id=str(i), url=f"https://news.ycombinator.com/item?id={i}",
                    title=t, published_at=old, fetched_at=old, metrics={"linked_url": f"https://www.youtube.com/watch?v=v{i}"})
            for i, t in enumerate(titles)]
    good = [RawItem(source="x", layer="primary", external_id=f"g{i}", url=f"https://x.com/a/{i}", title=f"Grok 5 付费 {i}",
                    published_at=old, fetched_at=old) for i in range(3)]
    ev_bad = build_event("youtube.com/watch", vids)        # every video under one key (the old bug)
    kling = build_event("topic:kling", vids)               # 1 of 14 items names Kling
    ok = cluster(good)[0]
    es.save_events([(e, lens.score(e, now=NOW)) for e in (ev_bad, kling, ok)], "barrier_gap", NOW)
    store.close()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import repair_events
    repair_events.main([db, "--apply"])
    left = {r[0] for r in sqlite3.connect(db).execute("SELECT canonical_key FROM events")}
    assert left == {ok.canonical_key} and ok.canonical_key == "topic:grok-5"
