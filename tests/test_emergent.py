from datetime import datetime, timedelta, timezone

from firstsignal import emergent
from firstsignal.cluster import cluster
from firstsignal.lens import Lens
from firstsignal.markets import board_of
from firstsignal.models import RawItem
from firstsignal.storage import Store
from firstsignal.topics import topic_of

NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
_n = iter(range(10**6))


def it(source, title, hours_ago=5, board="tech", url=None, **metrics):
    i = next(_n)
    return RawItem(source=source, layer="discussion", external_id=f"{source}-{i}", title=title,
                   url=url or f"https://e.test/{source}/{i}", published_at=NOW - timedelta(hours=hours_ago),
                   fetched_at=NOW, metrics={"board": board, **metrics})


SKYDIVE = [
    it("rss", "Meet Skydive", 40),
    it("hackernews", "Skydive", 39, points=900),
    it("x", "openai skydive is the most impressive tech demo i've ever seen", 38),
    it("telegram", "OpenAI 推出 Skydive，称 ChatGPT 操控电脑速度提升至 17 倍", 38),
    it("reddit_arctic", "OpenAI's new Skydive playing 2048. It responds up to 26x faster", 36),
    it("reddit_arctic", "Introducing Skydive: Interact with your computer as fast as you can think.", 36),
    it("x", "ChatGPT 推出 Skydive：说句话它就替你操作 Mac，只给 Pro 和 Business 高级席位", 35),
    it("reddit_arctic", "ChatGPT's Skydive clicks on your Mac before you finish speaking", 30),
    it("v2ex", "有人试用 OpenAI Skydive 吗？言出法随！就是太费额度了", 28),
    it("cn_tech_news", "26倍提速接管键鼠，OpenAI发布 Skydive让ChatGPT实时操作电脑", 20),
    it("reddit_arctic", "I made free voice control for Windows because Skydive is Mac-only", 18),
    it("reddit_arctic", "Skydive not available in Europe ?", 16),
    it("x", "Wow the new ChatGPT Skydive is VERY fast.", 12),
    it("reddit_arctic", "Open source Skydive", 10),
    it("v2ex", "Skydive 成功操作微信", 8),
    it("x", "Just did a bank transfer with Skydive, it's crazy fast.", 6),
    it("reddit_arctic", "Freefall: use OpenAI's actual Skydive model on Android", 5),
    it("cn_tech_news", "实测OpenAI Skydive，个人电脑四十年的键鼠时代，昨天开始退场了。", 4),
    # projects: keep their own events, but prove the clone wave
    it("github", "walidboulanouar/freefall: The #1 open-source alternative to OpenAI Skydive.", 30,
       url="https://github.com/walidboulanouar/freefall", stars=6000),
    it("github", "saadkamal/opensky: An experimental open-source alternative to OpenAI Skydive", 32,
       url="https://github.com/saadkamal/opensky", stars=900),
    it("github", "lymvista/DeskDive: Open-source 16 MB Rust alternative to OpenAI Skydive", 20,
       url="https://github.com/lymvista/deskdive", stars=400),
    it("github", "castor639/airglide: Open Source Skydive", 15, url="https://github.com/castor639/airglide"),
    it("hackernews", "Show HN: OpenDive – An open-source alternative to OpenAI's Skydive", 14),
    it("hackernews", "Freefall – Open-source alternative to OpenAI Skydive", 20),
    it("producthunt", "Opendive — Open-source Skydive alternative for Windows and macOS", 3),
    # Chinese mass platforms live on the cn board
    it("zhihu_hot", "如何看待 OpenAI 发布 Skydive，AI 操作电脑速度提升 26 倍？", 18, board="cn"),
    it("douyin_hot", "Skydive有多强", 2, board="cn"),
    it("douyin_hot", "Skydive会成为人类的贾维斯吗", 4, board="cn"),
]

# generic words across many sources, capitalised in headlines: must never become topics
NOISE = [it(src, title, h) for h, (src, title) in enumerate([
    ("hackernews", "Show HN: We launch our Video editor, Open-Source and free"),
    ("reddit_arctic", "Our Launch went badly, here's the Video"),
    ("x", "big launch today: new video model, open-source weights"),
    ("producthunt", "Launch day — open-source Video toolkit"),
    ("v2ex", "Launch 了一个 Video 工具，Open-Source"),
    ("hackernews", "Launch HN: Clipper (YC W27) – Video search, open-source"),
    ("reddit_arctic", "We open-sourced our video launch playbook"),
    ("x", "how to launch a video product in 2027"),
    ("telegram", "今日 Launch：Video 生成工具开源"),
    ("cn_tech_news", "Video 模型 Launch 一周回顾"),
], start=1)]

# "Figma" is a name, but it is talked about every day → not a burst
BASELINE = [it(src, f"Figma tip #{d}: auto layout tricks", 72 + 24 * d) for d in range(12)
            for src in ("hackernews", "x", "reddit_arctic")]
FIGMA_NOW = [it(src, f"Figma update {k}: variables in prototypes", 3 + k)
             for k, src in enumerate(("hackernews", "x", "reddit_arctic", "v2ex", "telegram", "devto"))]


def store_with(*groups):
    st = Store()
    for g in groups:
        st.upsert_items(g)
    return st


def test_skydive_is_detected_with_vendor_and_region_lock():
    st = store_with(SKYDIVE, NOISE, BASELINE, FIGMA_NOW)
    found = emergent.refresh(st, NOW)
    assert set(found) == {"skydive"}
    t = found["skydive"]
    assert t.name == "Skydive" and t.vendor == "OpenAI" and t.region_locked
    assert "freefall" not in found  # satellite of Skydive, not its own topic
    for word in ("launch", "video", "open-source", "open", "source", "figma"):
        assert word not in found


def test_common_words_never_become_topics_even_without_baseline():
    st = store_with(NOISE, [it("devto", "Launch your Video app, open-source edition", 2),
                                      it("lobsters", "Video launch notes (open-source)", 2)])
    assert emergent.refresh(st, NOW) == {}


def test_skydive_posts_merge_into_one_topic_event_that_reaches_the_board():
    st = store_with(SKYDIVE, NOISE)
    found = emergent.refresh(st, NOW)
    items = st.items(since=NOW - timedelta(hours=48))
    tech = [i for i in items if board_of(i) == "tech"]
    evs = cluster(tech, emergent=found, context=items)
    topic = [e for e in evs if e.canonical_key.startswith("topic:")]
    assert [e.canonical_key for e in topic] == ["topic:skydive"]
    ev = topic[0]
    titles = {i.title for i in ev.items}
    assert "Wow the new ChatGPT Skydive is VERY fast." in titles  # not swallowed by the generic gpt family
    assert "Skydive 成功操作微信" in titles and "Open source Skydive" in titles
    assert not any(i.source in ("github", "producthunt") or i.title.startswith("Show HN") for i in ev.items)
    # repos / Show HN / PH keep their own events …
    assert any(e.canonical_key == "gh:walidboulanouar/freefall" for e in evs)
    # … but count as the clone wave, and douyin/zhihu chatter counts as Chinese diffusion
    assert {"freefall", "opensky", "DeskDive", "airglide"} <= {a.lower() if a.islower() else a for a in ev.meta["alts"]}
    assert {"douyin_hot", "zhihu_hot", "v2ex"} <= set(ev.meta["zh_sources"])
    bd = Lens.load().score(ev, store=st, now=NOW)
    assert bd.total >= 60, bd.reasons
    assert bd.barrier_type == "访问门槛"
    assert any("OpenAI" in r and "不对国内" in r for r in bd.reasons)
    assert any(r.startswith("复刻差：已冒出") for r in bd.reasons)
    assert any("douyin_hot" in r for r in bd.reasons)


def test_topic_of_prefers_emergent_product_over_generic_family():
    found = emergent.refresh(store_with(SKYDIVE), NOW)
    assert topic_of("ChatGPT Skydive clicks for you", found) == "skydive"
    assert topic_of("试了一下最新推出的 Codex Skydive", found) == "skydive"
    assert topic_of("Skydive有多强", found) == "skydive"
    assert topic_of("给奇观降降温：关于GPT-6.3 Astra和Skydive的13点冷思考", found) is None  # two topics
    assert topic_of("ChatGPT Plus price change", found) == "gpt"
    assert topic_of("skydiving lessons in Ohio", found) is None


def test_emergent_topic_is_persisted_and_keeps_merging_after_the_burst():
    st = store_with(SKYDIVE)
    emergent.refresh(st, NOW)
    later = NOW + timedelta(days=4)  # burst is now baseline; only a trickle of new posts
    st.upsert_items([it("x", "Skydive now on Windows", -4 * 24 + 2)])
    found = emergent.refresh(st, later)
    assert "skydive" in found and found["skydive"].vendor == "OpenAI"
    assert emergent.refresh(st, later + timedelta(days=emergent.ACTIVE_DAYS + 1)) == {}


def test_risky_posts_stay_in_a_big_topic_as_a_tag():
    st = store_with(SKYDIVE)
    found = emergent.refresh(st, NOW)
    extra = [it("x", "Skydive 跑分 实测", 3), it("reddit_arctic", "Skydive fraud warning", 3)]
    ev = next(e for e in cluster([i for i in SKYDIVE + extra if board_of(i) == "tech"], emergent=found)
              if e.canonical_key == "topic:skydive")
    bd = Lens.load().score(ev, now=NOW)
    assert bd is not None and any(r.startswith("风险标签：") and "跑分" in r for r in bd.reasons)
    assert set(bd.hits["risk_severe"]) == {"跑分", "fraud"}                # scored with the risky posts in it
