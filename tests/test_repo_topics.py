"""Project topics: a hot repo's name, corroborated by posts over a week, becomes one card with the repo in it.

The posts are the ones production held about stablyai/orca on 2026-12-21 (titles, sources and times as stored)."""

from datetime import datetime, timedelta, timezone

import pytest

from firstsignal import emergent, llm, repo_topics
from firstsignal.cluster import THEME_DAYS, cluster, item_key, theme_backlog
from firstsignal.eventstore import EventStore
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.pipeline import score_events
from firstsignal.sources.github import GitHubSource, HotRule, hot_item
from firstsignal.storage import Store
from firstsignal.subjects import Subjects, topic_posts
from firstsignal.topics import item_topics, topics_in

NOW = datetime(2026, 12, 21, 5, 20, tzinfo=timezone.utc)
SINCE = NOW - timedelta(hours=48)
FLOOR = 25  # FS_LLM_FLOOR in production
_n = iter(range(10**6))


def post(source, title, when, text="", url=None, layer="discussion", **metrics):
    i = next(_n)
    ts = datetime.fromisoformat(f"2026-12-{when}:00+00:00") if isinstance(when, str) else NOW - timedelta(hours=when)
    return RawItem(source=source, layer=layer, external_id=f"{source}-{i}", title=title, text=text,
                   url=url or f"https://e.test/{source}/{i}", published_at=ts, fetched_at=NOW, metrics={"board": "tech", **metrics})


ORCA = [
    post("v2ex", "Orca 有使用的必要吗 还是说直接用 Codex 的 dot", "15T06:23", "bot 应该是就是未来的趋势了，但是感觉 Orca 有点重", replies=5),
    post("juejin_hot", "Mac电脑 Orca 使用入门教程｜接入 DeepSeek Harness（DSH）", "15T12:16"),
    post("juejin_hot", "Orca是什么，又不是什么", "15T12:16"),
    post("x", "开源 ADE 项目 Orca 不到 9 个月就冲破 17.7 万颗星，Meta 也收购了同领域的 Conductor，信息流里到处都是\"一个人同时指挥十几个编程 agent 赛马写代码\"的截图。", "16T17:06"),
    post("telegram", "今天跟刘小排老师学习了一下 orca", "17T08:46", "今天跟刘小排老师学习了一下 orca 感觉这比 astra 更震惊瘫坐..."),
    post("hackernews", "Orca – Run a fleet of bots with your own subscription", "17T16:43",
         url="https://news.ycombinator.com/item?id=50938506", linked_url="https://orca.dev", points=2),
    post("x", "用 Claude Code 的朋友，如果装了 Orca 看额度，赶紧自查一下，这里面真的埋了个隐蔽的雷。", "19T08:59",
         "查完 Orca 官方文档和 GitHub 源码，实锤了几个细节： 1. 默认确实开启：Settings → Accounts → Claude → Claude usage polling 是默认打开的。"),
    post("telegram", "orca 是下一个 opwnclaw", "19T09:51"),
    post("x", "🐂🐸 orca 增长很猛 https://t.co/7KFIJQmvmT", "19T11:21", linked_url="https://twitter.com/jinjingliang/status/2134114078742491151"),
    post("juejin_hot", "太强了！狂揽18万Star，Orca这个开源工具同时让多AI Agent组队帮你干活！", "19T12:52"),
    post("telegram", "用了 orca 之后，会让你觉得各种 personal agent 都是小玩具", "19T13:41"),
    post("juejin_hot", "为什么越来越多人用Orca？", "20T15:47"),
    # InfoQ's feed is stamped hours ahead of the scan that fetched it
    post("cn_tech_news", "前谷歌华人女工程师带队、4人9个月干出18万星开源爆款Orca：让Claude和Codex同台组队写代码", "21T09:55"),
]
# other things called Orca: none of them may end up in the card
OTHERS = [
    post("x", "Ok first audit @OrcaRouter ", "16T21:25"),
    post("github", "dualswapbot-dev/solana-sniper-bot: Solana Sniper Bot by DualSnipe — Windows user guide for token scanning, DEX "
         "routes and trade history. Covers Pump.fun, PumpSwap, Orca, Raydium, Meteora, Jupiter and Phoenix.", 20,
         url="https://github.com/dualswapbot-dev/solana-sniper-bot", layer="fact", stars=94),
    post("github", "hundredrabbits/Orca: Esoteric Programming Language", 30, url="https://github.com/hundredrabbits/Orca", layer="fact", stars=4800),
    post("github", "DimiMikadze/orca: Open source social network starter kit", 31, url="https://github.com/DimiMikadze/orca", layer="fact", stars=900),
    post("hackernews", "OrcaSlicer 2.4 released", 10, url="https://news.ycombinator.com/item?id=1", linked_url="https://github.com/SoftFever/OrcaSlicer/releases"),
    post("hackernews", "Orca Slicer 2.4 adds multi-plate printing for Bambu and Voron", 12, url="https://news.ycombinator.com/item?id=2", linked_url="https://www.orcaslicer.com/"),
    post("hackernews", "Orca raises swap fees on its Solana whirlpools", 14, url="https://news.ycombinator.com/item?id=3", linked_url="https://www.orca.so/blog/fees"),
    post("reddit_arctic", "Orcas sink another yacht off Gibraltar, crew rescued; the orca pod keeps returning", 9),
    post("hackernews", "Show HN: Orca Bridge – drive Orca from Emacs", 8, url="https://news.ycombinator.com/item?id=4", linked_url="https://example.org/orca-bridge"),
]
# what else was posted that week, so that "orca" is 6 posts in 48h against 7 before: no burst (production: ratio 3.1)
FILLER = [post(("hackernews", "reddit_arctic", "x")[i % 3], f"notes on database indexing, part {i}", 1 + i % 46) for i in range(300)] + \
         [post(("hackernews", "reddit_arctic", "x")[i % 3], f"notes on query planning, chapter {i}", 50 + i % 110) for i in range(600)]

ORCA_API = {"full_name": "stablyai/orca", "html_url": "https://github.com/stablyai/orca", "stargazers_count": 199774,
            "forks_count": 12945, "language": "TypeScript", "created_at": "2026-03-17T03:28:57Z", "owner": {"login": "stablyai"},
            "description": "Orca lets you run a fleet of bots with your own subscription (e.g. Claude Code, Grok, Agy, Codex). "
                           "Available on desktop, mobile and remote runtime.",
            "topics": ["ade", "agent-ide", "ai-agents", "automation", "bot", "claude-code", "codex", "ghostty", "grok-bot",
                       "hermes-agent", "mobile-app", "openclaw", "opencode", "orchestration", "runtime", "swarm", "terminal"]}


def orca_repo_item(store, now=NOW):
    base = GitHubSource({}, token="")._to_item(ORCA_API)
    it = hot_item(store, base, "trending", {"trending_7d": 19558 / 7}, now, HotRule(), base.published_at,
                  {"trending": {"weekly": 15}, "stars_week": 19558, "homepage": "https://orca.dev"})
    it.metrics["board"] = "tech"
    return it


def make_store(tmp_path, *groups, hot=True):
    store = Store(str(tmp_path / "r.db"))
    store.upsert_items([i for g in groups for i in g])
    if hot:
        store.upsert_items([orca_repo_item(store)])
    return store


def run(store, es=None, now=NOW):
    """The tech-board part of pipeline._run, without a judge: topics → backlog → cluster → score (→ save)."""
    topics = emergent.refresh(store, now)
    since = now - timedelta(hours=48)
    tech = store.items(since=since)
    older = [i for i in store.items(since=now - timedelta(days=THEME_DAYS)) if i.published_at < since]
    posts = topic_posts(tech + theme_backlog(tech, older, topics), topics)
    assign = Subjects(store.conn).assign({it.url: t for it, t in posts}, topics)
    tech += theme_backlog(tech, older, topics, assign)
    events = cluster(tech, emergent=topics, assign=assign, context=store.items(since=since))
    scored, _ = score_events(events, Lens.load(), store, now)
    hidden = 0
    if es is not None:
        es.save_events(scored, "barrier_gap", now)
        hidden = es.mark_merged([e for e, _ in scored], "tech", since=now - timedelta(days=THEME_DAYS + 1))
    return topics, {e.canonical_key: (e, bd) for e, bd in scored}, hidden


# ── the name guard: this week's trending names ──

@pytest.mark.parametrize("name, key", [
    ("orca", "orca"), ("Argus", "argus"), ("Decepticon", "decepticon"), ("cinetic", "cinetic"), ("libredesk", "libredesk"),
    ("LangBot", "langbot"), ("Kronos", "kronos"), ("immich", "immich"), ("OpenHack", "openhack"), ("anarlog", "anarlog"),
    ("VoiceStudio", "voicestudio"), ("hermes-agent", "hermes-agent"), ("Hentai-Park", "hentai-park"), ("knolo-core", "knolo-core"),
    # shaped like names; whether they are ordinary words is decided on the posts (below)
    ("plugins", "plugins"), ("magnitude", "magnitude"), ("skills", "skills"), ("context-mode", "context-mode"),
    # never topics, whatever the posts say
    ("claude-code-best-practice", None), ("gemini-skills", None), ("Claude-Red", None), ("deepseek-harness", None),
    ("GNM", None), ("ds4", None), ("ag-ui", None), ("bun", None), ("llama.cpp", None), ("awesome_lists", None),
    ("tools", None), ("open-source", None), ("9router", None),
])
def test_which_repo_names_can_be_topics(name, key):
    assert repo_topics.topic_key(name)[0] == key


def test_ordinary_words_are_not_names(tmp_path):
    skills = [post(s, t, 5 + i) for i, (s, t) in enumerate([
        ("hackernews", "I packaged my agent skills as a plugin"), ("reddit_arctic", "What skills do you give Claude Code?"),
        ("x", "these skills are wild, try them"), ("devto", "Writing better skills for coding agents"),
        ("v2ex", "分享几个好用的 skills"), ("juejin_hot", "Claude Code skills 入门"), ("hackernews", "A registry of reusable skills, straight from my agents directory")])]
    store = make_store(tmp_path, skills, hot=False)
    repo = repo_topics.Repo("mattpocock/skills", "Skills for Real Engineers. Straight from my .agents directory.", ["claude-code", "agents"])
    a = repo_topics.assess(repo, repo_topics._posts(store.conn, NOW - timedelta(days=7), NOW))
    assert a["key"] == "skills" and not a["promoted"] and "普通词" in a["why"] and a["capitalised"].startswith("0/")
    assert a["posts"] >= repo_topics.MIN_POSTS and len(a["sources"]) >= repo_topics.MIN_SOURCES  # it is the word test that stops it


# ── promotion ──

def test_the_burst_rule_alone_still_does_not_promote_orca(tmp_path):
    store = make_store(tmp_path, ORCA, OTHERS, FILLER, hot=False)
    assert "orca" not in emergent.refresh(store, NOW)
    assert (emergent.WINDOW_HOURS, emergent.MIN_ITEMS, emergent.MIN_SOURCES, emergent.BURST_RATIO) == (48, 6, 3, 5.0)


def test_a_hot_repo_and_a_week_of_posts_make_orca_a_topic(tmp_path):
    store = make_store(tmp_path, ORCA, OTHERS, FILLER)
    topics = emergent.refresh(store, NOW)
    t = topics["orca"]
    assert t.name == "Orca" and t.repo == "stablyai/orca" and t.vendor is None and not t.region_locked
    assert t.stats["items"] == 13 and len(t.stats["sources"]) == 6 and t.stats["strong"] >= repo_topics.MIN_STRONG
    assert t.stats["homepage"] == "https://orca.dev" and "codex" in t.stats["vocab"]
    found, report = repo_topics.corroborate(store.conn, NOW, topics)
    (a,) = report
    assert a["promoted"] and {m[3] for m in a["members"]} == {"link", "context", "name"}
    assert len(a["rejected"]) == 3  # the slicer with a space, the DEX, the whales (projects and glued names never get this far)
    # again, an hour later: the same single row
    emergent.refresh(store, NOW + timedelta(hours=1))
    rows = store.conn.execute("SELECT key, name, last_seen FROM emergent_topics WHERE key='orca'").fetchall()
    assert len(rows) == 1 and rows[0][1] == "Orca" and rows[0][2].startswith("2026-12-21T06:20")


def test_too_few_posts_or_nothing_tying_them_to_the_repo_is_not_enough(tmp_path):
    three = make_store(tmp_path / "a", ORCA[:3], FILLER)  # 3 posts from 2 sources
    assert "orca" not in emergent.refresh(three, NOW)
    bare = [p for p in ORCA if p.title in {"Orca是什么，又不是什么", "今天跟刘小排老师学习了一下 orca", "orca 是下一个 opwnclaw",
                                           "为什么越来越多人用Orca？", "用了 orca 之后，会让你觉得各种 personal agent 都是小玩具"}]
    loose = make_store(tmp_path / "b", bare, FILLER)  # 5 posts, 2 sources, but the name is all they share with the repo
    (a,) = repo_topics.corroborate(loose.conn, NOW)[1]
    assert not a["promoted"] and a["posts"] == 5 and a["strong"] == 0 and "对上这个仓库" in a["why"]


def test_a_topic_that_was_there_before_is_left_alone(tmp_path):
    store = make_store(tmp_path, ORCA, FILLER)
    emergent._conn(store)
    store.conn.execute("INSERT INTO emergent_topics VALUES ('orca', 'Orca', 'Meta', 0, ?, ?, '{\"items\": 9}')",
                       ((NOW - timedelta(days=2)).isoformat(), (NOW - timedelta(hours=3)).isoformat()))
    store.conn.commit()
    topics, events, _ = run(store)
    assert topics["orca"].repo is None and topics["orca"].vendor == "Meta"
    assert "gh:stablyai/orca" in events  # the repo keeps its own event; the burst card is built as it always was
    assert all(i.source != "github" for i in events["topic:orca"][0].items)


def test_a_name_that_bursts_in_the_same_run_gains_the_repo(tmp_path):
    store = make_store(tmp_path, ORCA)  # nothing else in the database: six posts in 48h are a burst by themselves
    assert emergent.detect(emergent._rows(store.conn, SINCE, NOW), [])  # the burst rule fires
    topics = emergent.refresh(store, NOW)
    assert topics["orca"].repo == "stablyai/orca"
    assert emergent.refresh(store, NOW + timedelta(hours=1))["orca"].repo == "stablyai/orca"  # and keeps it when it bursts again


# ── other things of the same name ──

@pytest.mark.parametrize("title, linked, expected", [
    ("Orca – Run a fleet of bots with your own subscription", "https://orca.dev", "link"),
    ("Orca 0.9", "https://github.com/stablyai/orca/releases/tag/v0.9", "link"),
    ("Orca 有使用的必要吗 还是说直接用 Codex 的 dot", None, "context"),
    ("为什么越来越多人用Orca？", None, "name"),
    ("orca 是下一个 opwnclaw", None, "name"),
    ("Orca is wild", None, "name"),
    ("Mac电脑 Orca 使用入门教程｜接入 DeepSeek Harness（DSH）", None, "name"),
    ("Orca Slicer 2.4 adds multi-plate printing for Bambu and Voron", None, None),  # a longer name
    ("Orca DEX 手续费又涨了", None, None),
    ("Trying the new Orca Security scanner on our cluster", None, None),
    ("Orca raises swap fees on its Solana whirlpools", "https://www.orca.so/blog/fees", None),  # another site of that name
    ("orca", "https://github.com/hundredrabbits/Orca", None),  # another repo of that name
    ("Orcas sink another yacht off Gibraltar, crew rescued; the orca pod keeps returning", None, None),  # nothing of the project in it
    ("Solana Sniper Bot by DualSnipe — Windows user guide for token scanning, DEX routes and trade history. "
     "Covers Pump.fun, PumpSwap, Orca, Raydium, Meteora, Jupiter and Phoenix.", "https://github.com/dualswapbot-dev/solana-sniper-bot", None),
])
def test_what_ties_a_post_to_the_repo(tmp_path, title, linked, expected):
    store = make_store(tmp_path, ORCA, FILLER)
    topic = emergent.refresh(store, NOW)["orca"]
    assert repo_topics.evidence(title, "", "https://e.test/p", linked, topic) == expected


def test_glued_names_and_handles_never_name_the_topic(tmp_path):
    store = make_store(tmp_path, ORCA, FILLER)
    topics = emergent.refresh(store, NOW)
    for title in ("OrcaSlicer 2.4 released", "Ok first audit @OrcaRouter ", "RankOrca (free, MIT)", "系统通过OrcaBot实现了从OKR计划拆解"):
        assert topics_in(title, topics) == set()


# ── one card ──

def test_orca_is_one_event_with_the_repo_and_the_posts(tmp_path):
    store = make_store(tmp_path, ORCA, OTHERS, FILLER)
    topics, events, _ = run(store)
    ev, bd = events["topic:orca"]
    assert ev.title == "话题：Orca（14 条讨论）" and ev.meta["repo"] == "stablyai/orca" and ev.meta["emergent"]
    urls = {i.url for i in ev.items}
    assert urls == {p.url for p in ORCA} | {"https://github.com/stablyai/orca"}  # the week's posts, not only the last 48h
    assert not urls & {o.url for o in OTHERS} and "gh:stablyai/orca" not in events
    assert {i.source for i in ev.items} == {"v2ex", "juejin_hot", "x", "telegram", "hackernews", "cn_tech_news", "github"}
    # every other Orca is where it would be without the topic: an event of its own
    for key in ("gh:dualswapbot-dev/solana-sniper-bot", "gh:hundredrabbits/orca", "gh:dimimikadze/orca", "orca.so/blog/fees",
                "orcaslicer.com", "example.org/orca-bridge"):
        assert key in events and len(events[key][0].items) == 1
    # the rule score reaches the judge on what the card holds: star velocity and spread, no bonus of its own
    assert bd.total >= FLOOR
    assert bd.components["velocity"] == 15 and bd.components["spread"] >= 7 and bd.components["evidence"] == 4
    assert any("2794 star/天" in r for r in bd.reasons) and any("横跨 7 个信源" in r for r in bd.reasons)
    assert any("v2ex" in r and "juejin_hot" in r for r in bd.reasons)  # the V2EX thread is six days old: the card's own days count
    assert set(bd.penalties) <= {"no_gap_signal", "late_signal"} and "barrier" in bd.components


def test_the_repo_alone_stays_a_repo_event(tmp_path):
    store = make_store(tmp_path, FILLER)
    topics, events, _ = run(store)
    assert "orca" not in topics and not any(k.startswith("topic:") for k in events)
    ev, bd = events["gh:stablyai/orca"]
    assert len(ev.items) == 1 and bd.total >= FLOOR


def test_a_post_about_claude_code_and_orca_is_an_orca_post_but_two_models_are_two(tmp_path):
    store = make_store(tmp_path, ORCA, FILLER)
    topics = emergent.refresh(store, NOW)
    assert topics_in("用 Claude Code 的朋友，如果装了 Orca 看额度", topics) == {"claude-code", "orca"}
    assert item_topics(post("x", "用 Claude Code 的朋友，如果装了 Orca 看额度", 3), topics) == {"orca"}
    assert item_topics(post("x", "GPT-6.3 Astra 和 Orca 哪个更值得订阅", 3), topics) == {"gpt-6.3-astra", "orca"}  # not Orca's own ecosystem
    assert item_topics(post("x", "Orca Slicer 2.4 发布", 3), topics) == set()


def test_without_project_topics_nothing_changes():
    burst = {"skydive": emergent.EmergentTopic(key="skydive", name="Skydive", vendor="OpenAI", region_locked=True)}
    for title in ("ChatGPT Skydive is fast", "Claude Code 又封号了", "GPT-6.3 Astra vs Gemini 3 Pro", "Skydive 成功操作微信", "nothing here"):
        for em in (None, {}, burst):
            assert item_topics(post("x", title, 3), em) == topics_in(title, em)
    # a vendor's burst topic still keeps projects out of its card, and counts them as clones
    items = [post("x", "ChatGPT Skydive is fast", 5), post("v2ex", "Skydive 成功操作微信", 4), post("hackernews", "OpenAI Skydive review", 3),
             post("github", "walid/freefall: The #1 open-source alternative to OpenAI Skydive.", 6, url="https://github.com/walid/freefall",
                  layer="fact", stars=6000)]
    events = {e.canonical_key: e for e in cluster(items, emergent=burst)}
    assert set(events) == {"topic:skydive", "gh:walid/freefall"} and len(events["topic:skydive"].items) == 3
    assert events["topic:skydive"].meta["alts"] == ["freefall"]


# ── what happens to the events production already stored ──

def test_single_post_events_are_hidden_under_the_card_and_a_second_run_changes_nothing(tmp_path):
    store = make_store(tmp_path, ORCA, OTHERS, FILLER, hot=False)
    es = EventStore(store)
    for at in (NOW - timedelta(days=4), NOW - timedelta(days=2), NOW - timedelta(minutes=5)):  # runs before the repo was flagged
        _, before, _ = run(store, es, now=at)
        assert "topic:orca" not in before
    old = {r[0]: r[1] for r in store.conn.execute("SELECT id, canonical_key FROM events WHERE lower(title) LIKE '%orca%' AND title NOT LIKE '话题%'")}
    orca_events = {i for i, key in old.items() if any(key == item_key(p) for p in ORCA)}
    # one event per post, each below the floor, as in production; the V2EX thread also names Codex and sat in
    # that card instead, so it never had an event of its own (production has none for it either)
    assert len(orca_events) == 12
    ids = sorted(orca_events)
    in_ids = "id IN (%s)" % ",".join("?" * len(ids))
    assert max(r[0] for r in store.conn.execute(f"SELECT score FROM events WHERE {in_ids}", ids)) < FLOOR

    store.upsert_items([orca_repo_item(store)])  # the next scan flags the repo
    _, events, hidden = run(store, es)
    card = events["topic:orca"][0]
    assert len(card.items) == 14  # all thirteen posts, the V2EX thread included, and the repo
    merged = dict(store.conn.execute("SELECT id, merged_into FROM events WHERE merged_into IS NOT NULL"))
    assert hidden == 12 and set(merged) == orca_events and set(merged.values()) == {card.id}  # also the six-day-old ones
    visible = {e["canonical_key"] for e in es.list_events(q="orca", board="tech", limit=500)}
    assert "topic:orca" in visible and not visible & {old[i] for i in orca_events}
    assert {"gh:hundredrabbits/orca", "orca.so/blog/fees"} <= visible  # the other Orcas are still their own cards
    assert store.conn.execute(f"SELECT COUNT(*) FROM events WHERE {in_ids}", ids).fetchone()[0] == 12  # nothing deleted

    snapshot = store.conn.execute("SELECT id, canonical_key, merged_into, score, items_json FROM events ORDER BY id").fetchall()
    _, _, hidden_again = run(store, es)
    assert hidden_again == 0
    assert store.conn.execute("SELECT id, canonical_key, merged_into, score, items_json FROM events ORDER BY id").fetchall() == snapshot


# ── the post classifier (subjects.py) and the judge are told what the project is ──

def test_the_classifier_knows_the_repo_and_the_projects_own_links_are_not_asked(tmp_path):
    store = make_store(tmp_path, ORCA, OTHERS, FILLER)
    EventStore(store)  # the classifier looks at the stored card for more titles
    topics = emergent.refresh(store, NOW)
    tech = store.items(since=NOW - timedelta(days=THEME_DAYS))
    posts = [(it, t) for it, t in topic_posts(tech, topics) if t == "orca"]
    assert len(posts) == 14
    prompts = []

    def judge(prompt, **kw):
        prompts.append(prompt)
        whale = "为什么越来越多人用Orca" in prompt
        return '{"subject": "%s", "product": "", "confidence": 90, "reason": "x"}' % ("unrelated" if whale else "topic")

    subj = Subjects(store.conn)
    stats = subj.judge(posts, NOW, topics, call=judge)
    assert stats["official"] == 2 and stats["asked"] == 12  # the repo's own item and the HN post linking to orca.dev
    assert all("GitHub 开源项目 stablyai/orca：Orca lets you run a fleet of bots" in p for p in prompts)
    rule = dict(store.conn.execute("SELECT url, reason FROM topic_subjects WHERE model='rule'"))
    assert set(rule) == {"https://github.com/stablyai/orca", "https://news.ycombinator.com/item?id=50938506"}
    # a post the classifier calls another thing of that name leaves the card, like under any topic
    _, events, _ = run(store)
    out = next(p for p in ORCA if p.title == "为什么越来越多人用Orca？")
    assert out.url not in {i.url for i in events["topic:orca"][0].items} and item_key(out) in events
    assert len(events["topic:orca"][0].items) == 13


def test_the_judge_reads_the_repo_first(tmp_path):
    store = make_store(tmp_path, ORCA, FILLER)
    _, events, _ = run(store)
    ev, bd = events["topic:orca"]
    items, _ = llm._judged_items(ev)
    assert items[0].source == "github" and len(items) == llm.TOPIC_SAMPLE and len({i.source for i in items}) == 7
    prompt = llm._prompt(ev, bd)
    assert "GitHub 仓库 stablyai/orca" in prompt and "199,774 star" in prompt


def test_the_card_window_matches_the_window_the_name_was_counted_over():
    assert repo_topics.WINDOW_DAYS == THEME_DAYS
