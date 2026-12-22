"""Posts that name a model but are about somebody else's product leave the model's topic card (subjects.py)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from firstsignal import llm, pipeline, subjects
from firstsignal.cluster import cluster, theme_backlog
from firstsignal.eventstore import EventStore
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.pipeline import score_events
from firstsignal.storage import Store

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def hn(i, title, link, points=1, hours=3, text=""):
    return RawItem(source="hackernews", layer="discussion", external_id=str(i), url=f"https://news.ycombinator.com/item?id={i}",
                   title=title, text=text, published_at=NOW - timedelta(hours=hours),
                   metrics={"points": points, "num_comments": points // 2, "linked_url": link, "hn_id": i})


SELLER = hn(50972876, "Cheapest/Fastest Uncensored DeepSeek v4.1 1214 Flash – 812 token/s",
            "https://compute.cheap/models/deepseek-v4-1-flash", points=228)
BENCH1 = hn(50955715, "DeepSeek V4.1 Flash scores 31% on ARC-AGI-3", "https://twitter.com/arcprize/status/1")
BENCH2 = hn(50955810, "ARC Prize: DeepSeek V4.1 Flash results", "https://arcprize.org/blog/deepseek-v4-1")
OFFICIAL = hn(50950001, "DeepSeek V4.1 release notes", "https://api-docs.deepseek.com/news/v4.1", points=40)


def _fake(answers):
    """A judge: classification prompts answered from `answers` (title → subject, confidence), lead prompts with a verdict."""
    asked = []

    def call(user, client=None, system=None, max_tokens=0, model=None):
        if system == subjects.SYSTEM:
            title = user.split("标题：")[1].split("\n")[0]
            asked.append(title)
            subj, conf = answers.get(title, ("topic", 90))
            return json.dumps({"subject": subj, "product": "compute.cheap" if subj == "third_party" else "",
                               "confidence": conf, "reason": "测试"}, ensure_ascii=False)
        return json.dumps({"checks": {"paid": "自述"}, "opportunity_score": 50, "barrier_type": "复刻差", "kind": "新产品",
                           "one_liner_zh": "便宜推理站", "barrier_desc_zh": "b", "risk_zh": "r", "headline_zh": "第三方便宜推理站",
                           "bridge_ideas_zh": ["a", "b", "c"]}, ensure_ascii=False)
    return call, asked


@pytest.fixture
def db(tmp_path, monkeypatch):
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    store = Store(str(tmp_path / "t.db"))
    yield store, EventStore(store)
    store.close()


def test_own_posts_keep_their_identity_in_cluster():
    evs = cluster([SELLER, BENCH1, BENCH2])
    assert [e.canonical_key for e in evs if len(e.items) == 3] == ["topic:deepseek-v4.1"]
    evs = cluster([SELLER, BENCH1, BENCH2], assign={SELLER.url: None})
    topic = [e for e in evs if e.canonical_key.startswith("topic:")]
    assert len(topic) == 1 and {i.url for i in topic[0].items} == {BENCH1.url, BENCH2.url}
    assert topic[0].title.endswith("（2 条讨论）")
    alone = [e for e in evs if SELLER.url in {i.url for i in e.items}]
    assert len(alone) == 1 and len(alone[0].items) == 1 and not alone[0].canonical_key.startswith("topic:")


def test_a_lone_topic_post_after_the_split_is_no_card():
    evs = cluster([SELLER, BENCH1], assign={SELLER.url: None})
    assert not any(e.canonical_key.startswith("topic:") for e in evs) and len(evs) == 2


def test_classification_is_cached_official_links_skip_the_judge_and_doubt_keeps_the_post(db):
    store, _ = db
    s = subjects.Subjects(store.conn)
    shaky = hn(7, "DeepSeek V4.1 on my laptop, somewhat", "https://someblog.dev/x")
    call, asked = _fake({SELLER.title: ("third_party", 92), shaky.title: ("third_party", 60)})
    posts = subjects.topic_posts([SELLER, BENCH1, BENCH2, OFFICIAL, shaky])
    assert {t for _, t in posts} == {"deepseek-v4.1"}
    st = s.judge(posts, NOW, call=call)
    assert OFFICIAL.title not in asked and st["official"] == 1 and st["asked"] == 4 and st["split"] == 1
    every = {i.url: "deepseek-v4.1" for i in (SELLER, BENCH1, BENCH2, OFFICIAL, shaky)}
    assert s.assign(every) == {SELLER.url: None}  # 60 is not sure enough: the post stays
    assert s.assign({SELLER.url: "deepseek"}) == {SELLER.url: None}  # the family card of the same model
    assert s.assign({SELLER.url: "gemini"}) == {}
    asked.clear()
    s.judge(posts, NOW, call=call)
    assert asked == []


def test_budget_goes_to_the_loudest_posts_first(db):
    store, _ = db
    call, asked = _fake({})
    subjects.Subjects(store.conn).judge(subjects.topic_posts([BENCH1, SELLER, BENCH2]), NOW, call=call, max_calls=1)
    assert asked == [SELLER.title]


def test_resale_theme_posts_are_not_asked(db):
    store, _ = db
    call, asked = _fake({})
    p = RawItem(source="v2ex", layer="discussion", external_id="r", url="https://v2ex.com/t/1", title="ChatGPT Plus 代充 稳定 低价",
                published_at=NOW - timedelta(hours=2))
    posts = subjects.topic_posts([p])
    assert posts and all(subjects.skip(t) for _, t in posts)
    subjects.Subjects(store.conn).judge(posts, NOW, call=call)
    assert asked == []


def test_theme_backlog_leaves_own_posts_out():
    fresh = RawItem(source="v2ex", layer="discussion", external_id="a", url="https://v2ex.com/t/a", title="Claude 又封号了，申诉无果",
                    published_at=NOW - timedelta(hours=2))
    old = RawItem(source="v2ex", layer="discussion", external_id="b", url="https://v2ex.com/t/b", title="Claude 封号潮，大家怎么办",
                  published_at=NOW - timedelta(days=3))
    assert theme_backlog([fresh], [old]) == [old]
    assert theme_backlog([fresh], [old], assign={old.url: None}) == []


def test_split_stored_cards(db, monkeypatch):
    store, es = db
    lens = Lens.load()
    items = [SELLER, BENCH1, BENCH2]
    store.upsert_items(items)
    scored, _ = score_events(cluster(items), lens, store, NOW)
    es.save_events(scored, lens.name, NOW)
    card = store.conn.execute("SELECT * FROM events WHERE canonical_key='topic:deepseek-v4.1'").fetchone()
    assert card and len(json.loads(card["items_json"])) == 3
    call, asked = _fake({SELLER.title: ("third_party", 95)})
    monkeypatch.setattr(llm, "_call", call)

    out = subjects.split_stored(store, es, lens, NOW, call=call)
    assert out["cards"] == 1 and out["posts"] == 1 and out["events"] == 1 and out["judged"] == 1
    assert out["rejudged_cards"] == 1 and out["hidden_cards"] == 0
    card = store.conn.execute("SELECT * FROM events WHERE id=?", (card["id"],)).fetchone()
    assert {i["url"] for i in json.loads(card["items_json"])} == {BENCH1.url, BENCH2.url}
    assert card["title"].endswith("（2 条讨论）") and card["merged_into"] is None
    new = store.conn.execute("SELECT * FROM events WHERE id=?", (out["split"][0][0],)).fetchone()
    assert new["merged_into"] is None and json.loads(new["items_json"])[0]["url"] == SELLER.url
    assert json.loads(new["llm_json"])["headline_zh"] == "第三方便宜推理站"
    # a run afterwards builds the same split from the cache: no new questions
    asked.clear()
    s = subjects.Subjects(store.conn)
    posts = subjects.topic_posts(items)
    s.judge(posts, NOW, call=call)
    assert asked == [] and s.assign({i.url: t for i, t in posts}) == {SELLER.url: None}
    # nothing left to split
    assert subjects.split_stored(store, es, lens, NOW, call=call)["cards"] == 0


def test_split_hides_a_card_left_with_one_post(db, monkeypatch):
    store, es = db
    lens = Lens.load()
    items = [SELLER, BENCH1]
    store.upsert_items(items)
    scored, _ = score_events(cluster(items), lens, store, NOW)
    es.save_events(scored, lens.name, NOW)
    call, _ = _fake({SELLER.title: ("third_party", 95)})
    monkeypatch.setattr(llm, "_call", call)
    out = subjects.split_stored(store, es, lens, NOW, call=call)
    assert out["hidden_cards"] == 1 and out["events"] == 2
    card = store.conn.execute("SELECT * FROM events WHERE canonical_key='topic:deepseek-v4.1'").fetchone()
    assert card["merged_into"] is not None
    visible = {json.loads(r["items_json"])[0]["url"] for r in store.conn.execute("SELECT * FROM events WHERE merged_into IS NULL")}
    assert visible == {SELLER.url, BENCH1.url}


def x(i, title, hours=2):
    return RawItem(source="x", layer="discussion", external_id=str(i), url=f"https://x.com/s/{i}", title=title,
                   published_at=NOW - timedelta(hours=hours), metrics={"likes": 3})


SHOP = x(1, "Claude 基本 0 封号率，Max 账号现货，质保 30 天")
BAN1 = x(2, "Claude 又封号了，申诉没人理")
BAN2 = x(3, "这周 Claude 封号潮，大家都怎么办")
RESALE1 = x(4, "Claude Pro 代充 稳定低价")
RESALE2 = x(5, "Claude 成品号 出售")


def test_a_shop_in_the_ban_card_moves_to_the_resale_card(db):
    store, _ = db
    evs = {e.canonical_key: e for e in cluster([SHOP, BAN1, BAN2, RESALE1, RESALE2])}
    assert SHOP.url in {i.url for i in evs["topic:claude-ban"].items}
    call, _ = _fake({SHOP.title: ("resale", 90)})
    s = subjects.Subjects(store.conn)
    posts = subjects.topic_posts([SHOP, BAN1, BAN2, RESALE1, RESALE2])
    s.judge(posts, NOW, call=call)
    assign = s.assign({i.url: t for i, t in posts})
    assert assign == {SHOP.url: "claude-resale"}
    evs = {e.canonical_key: e for e in cluster([SHOP, BAN1, BAN2, RESALE1, RESALE2], assign=assign)}
    assert {i.url for i in evs["topic:claude-resale"].items} == {SHOP.url, RESALE1.url, RESALE2.url}
    assert {i.url for i in evs["topic:claude-ban"].items} == {BAN1.url, BAN2.url}
    # older shop posts follow the same way into a resale wave that is active now
    assert theme_backlog([RESALE1], [SHOP], assign=assign) == [SHOP]


def test_a_resale_post_under_a_specific_model_stays():
    assert subjects.resale_theme("gpt-6.3-astra") is None and subjects.resale_theme("gpt") == "gpt-resale"
    assert subjects.resale_theme("claude-ban") == "claude-resale" and subjects.resale_theme("deepseek") is None


def test_the_judge_sees_other_titles_of_the_card(db):
    store, _ = db
    seen = []

    def call(user, client=None, system=None, max_tokens=0, model=None):
        seen.append(user)
        return json.dumps({"subject": "topic", "confidence": 90, "product": "", "reason": "r"})
    subjects.Subjects(store.conn).judge(subjects.topic_posts([SELLER, BENCH1]), NOW, call=call)
    s0 = next(u for u in seen if SELLER.title in u.split("【帖子】")[1])
    assert BENCH1.title in s0.split("【帖子】")[0]


def test_split_stored_moves_shops_into_the_stored_resale_card(db, monkeypatch):
    store, es = db
    lens = Lens.load()
    items = [SHOP, BAN1, BAN2, RESALE1, RESALE2]
    store.upsert_items(items)
    scored, _ = score_events(cluster(items), lens, store, NOW)
    es.save_events(scored, lens.name, NOW)
    call, _ = _fake({SHOP.title: ("resale", 90)})
    monkeypatch.setattr(llm, "_call", call)
    out = subjects.split_stored(store, es, lens, NOW, call=call)
    assert out["moved"] == 1 and out["posts"] == 0 and out["events"] == 0 and out["rejudged_cards"] == 2
    rows = {r["canonical_key"]: r for r in store.conn.execute("SELECT * FROM events WHERE merged_into IS NULL")}
    assert {i["url"] for i in json.loads(rows["topic:claude-resale"]["items_json"])} == {SHOP.url, RESALE1.url, RESALE2.url}
    assert rows["topic:claude-resale"]["title"].endswith("（3 条讨论）")
    assert {i["url"] for i in json.loads(rows["topic:claude-ban"]["items_json"])} == {BAN1.url, BAN2.url}


def test_events_a_run_split_but_did_not_judge_get_judged(db, monkeypatch):
    store, es = db
    lens = Lens.load()
    items = [SELLER, BENCH1, BENCH2]
    store.upsert_items(items)
    call, _ = _fake({SELLER.title: ("third_party", 95)})
    monkeypatch.setattr(llm, "_call", call)
    s = subjects.Subjects(store.conn)
    posts = subjects.topic_posts(items)
    s.judge(posts, NOW, call=call)
    # a run split it but had no budget left: saved with the rule score, capped
    scored, _ = score_events(cluster(items, assign=s.assign({i.url: t for i, t in posts})), lens, store, NOW)
    for _, bd in scored:
        pipeline.cap_unjudged(bd)
    es.save_events(scored, lens.name, NOW)
    out = subjects.split_stored(store, es, lens, NOW, call=call)
    assert out["cards"] == 0 and out["late_judged"] == 1
    row = next(r for r in store.conn.execute("SELECT * FROM events") if SELLER.url in r["items_json"])
    assert json.loads(row["llm_json"])["_v"] == llm.VERDICT_VERSION
    assert "unjudged" not in json.loads(row["breakdown_json"])["penalties"]
