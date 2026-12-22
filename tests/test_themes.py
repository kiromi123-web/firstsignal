"""Vendor themes (themes.py): a ban wave / 代充 posts about one vendor become one card, old singles fold in."""

from datetime import datetime, timedelta, timezone

from firstsignal import themes
from firstsignal.cluster import cluster, item_topic, theme_backlog
from firstsignal.eventstore import EventStore
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.pipeline import run
from firstsignal.storage import Store
from firstsignal.topics import display, fold_key, is_region_locked

from test_pipeline import FakeSource, ListSink, cfg

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def it(i, title, text="", source="x", hours_ago=1, **metrics):
    return RawItem(source=source, layer="primary", external_id=str(i), url=f"https://e.test/{source}/{i}",
                   title=title, text=text, published_at=NOW - timedelta(hours=hours_ago), fetched_at=NOW, metrics=metrics)


def test_vendor_and_kind_pair_up():
    t = themes.theme_in
    assert t("@Andy_whhh Claude还在加大力度封号") == "claude-ban"
    assert t("Anthropic 风控收紧，海外用户也被误封") == "claude-ban"
    assert t("Claude 成品号｜Max / Ultra｜API 服务") == "claude-resale"
    assert t("来个美区 gpt 代充 我需要充 20x 的") == "gpt-resale"
    assert t("Gemini Team 账号被封停，多人收到中止邮件") == "gemini-ban"
    assert t("My Claude account was banned with no reason") == "claude-ban"
    # several vendors sold together, or just "AI": the generic 代充 theme
    assert t("ChatGPT Plus / Claude Pro 代充，自助下单秒到账") == "ai-resale"
    assert t("最近闲鱼搜不到 AI 代充后，不少人找不到靠谱渠道") == "ai-resale"
    # selling is what the post does, the ban is the hook
    assert t("听说今天claude大封号，gpt gemini代充，冲你自己号上") == "ai-resale"
    # the ban word goes with its own clause's vendor; two vendors banning at once are two stories
    assert t("我能用 Gemini 还得绕 IP，用 claude 更是全封号") == "claude-ban"
    assert t("Claude 和 Gemini 都在封号") is None
    # comparisons and questions
    assert t("Gemini不封号") is None and t("两个模型差不多，但是GPT不会封号") is None
    assert t("max 升 ultra 这个验证有没有封号的风险？ #Claude") == "claude-ban"
    assert t("Claude Max 竟然真的没有被封号！") == "claude-ban"
    # handles and links are not mentions; no vendor → no theme
    assert t("@grok 他是在做代付生意么？") is None
    assert t("美区苹果账号被封，礼品卡余额没了") is None
    assert t("Claude Code 上线语音改代码") is None


def test_body_is_read_for_short_posts_and_own_products_stay_out():
    assert themes.theme_of_item("怎么说呢", "怎么说呢 只能启动备用号继续充值了 推特一搜都是claude防封教程", "x") == ("claude-ban", False)
    assert themes.theme_of_item("一篇长文", "Claude 封号……", "cn_tech_news") == (None, False)  # articles: title only
    assert themes.theme_of_item("[产品自荐] 担心 Claude 封号？聊聊 XClaude 的独享中转", "", "v2ex")[0] is None
    assert themes.theme_of_item("做了个多模型 AI 工作台 + API 中转", "", "v2ex")[0] is None
    assert themes.theme_of_item("Claude 中转站测评", "", "v2ex", {"node": "create"})[0] is None


def test_theme_vs_model_topic():
    # a ban is about the vendor's accounts, whatever model the post names
    assert item_topic(it(1, "Claude Code 又开始封号了")) == "claude-ban"
    # a 中转 post naming a new model stays that model's demand evidence (topics.py behaviour)
    assert item_topic(it(2, "GPT 6.3 Astra 代充 112 元，不降智")) == "gpt-6.3-astra"
    assert item_topic(it(3, "ChatGPT Plus 代充 112 元")) == "gpt-resale"
    # another vendor's ban next to a product = two things → its own event
    assert item_topic(it(4, "GPT 6.3 Astra 真香，Claude 封号的都来")) is None
    # the body only counts when the title names nothing
    assert item_topic(it(5, "Claude Opus 5.5 写代码太强", "可惜老封号")) == "claude-5.5-opus"


def test_ban_posts_merge_into_one_theme_card_and_keep_unrelated_apart():
    posts = [it(1, "@Andy_whhh Claude还在加大力度封号"), it(2, "一堆人claude被封号，多半是身份被锁定"),
             it(3, "Anthropic 内部有工程师，分享 Claude 封号的初衷"), it(4, "结帖：Claude 账号无法恢复", "账号被 hold 了", "v2ex"),
             it(5, "Claude频繁封号还不退款引起众怒", source="cn_tech_news"),
             it(6, "Claude 成品号｜Max / Ultra"), it(7, "Claude Pro 代充 142 元起"),
             it(8, "Claude Duet 正式开放"), it(9, "Claude Duet 体验"),
             it(10, "[产品自荐] 担心 Claude 封号？XClaude 独享中转", source="v2ex"),
             it(11, "Show HN: Claude ban checker", source="hackernews")]
    evs = {e.canonical_key: e for e in cluster(posts)}
    ban = evs["topic:claude-ban"]
    assert sorted(i.external_id for i in ban.items) == ["1", "2", "3", "4", "5"]
    assert ban.title == "话题：Claude 封号/风控收紧（5 条讨论）"
    assert ban.meta["theme"] == "ban" and ban.meta["vendor"] == "Anthropic"
    assert len(evs["topic:claude-resale"].items) == 2 and len(evs["topic:claude-duet"].items) == 2
    assert sum(1 for k in evs if not k.startswith("topic:")) == 2  # the product posts keep their own events
    bd = Lens.load().score(ban, now=NOW)
    assert bd.barrier_type in ("访问门槛", "政策变化") and any("Anthropic不对国内" in r for r in bd.reasons)
    # a theme is not a product launch: it never folds under the vendor's model cards
    assert fold_key("claude-ban") is None and fold_key("claude-duet") == "Anthropic"
    assert is_region_locked("claude-ban") and is_region_locked("ai-resale")
    assert display("ai-resale") == "境外 AI 代充/成品号/中转"


def test_backlog_pulls_older_posts_only_into_active_themes():
    fresh = [it(1, "Claude 又大面积封号了"), it(2, "Claude Duet 体验")]
    older = [it(3, "Claude 封号潮前后 TPS 对比", hours_ago=100), it(4, "ChatGPT Plus 代充 112", hours_ago=100),
             it(5, "Claude Duet 正式开放", hours_ago=100)]
    assert [i.external_id for i in theme_backlog(fresh, older)] == ["3"]  # no fresh 代充 post, Duet is a product topic


def test_absorbed_singles_are_hidden_not_deleted(tmp_path):
    store = Store(str(tmp_path / "m.db"))
    es = EventStore(store)
    lens = Lens.load()
    a, b = it(1, "Claude还在加大力度封号", hours_ago=60), it(2, "一堆人claude被封号", hours_ago=1)
    other = it(3, "Unrelated indie launch hits $5k MRR", hours_ago=60)
    first = cluster([a, other])
    es.save_events([(e, lens.score(e, now=NOW)) for e in first], "barrier_gap", NOW)
    single = next(e for e in first if e.items[0].external_id == "1")
    es.set_llm(single.id, {"headline_zh": "Claude 封号加码", "opportunity_score": 40})
    assert len(es.list_events(board="tech")) == 2
    topic = cluster([b] + theme_backlog([b], [a]))
    assert [e.canonical_key for e in topic] == ["topic:claude-ban"]
    es.save_events([(e, lens.score(e, now=NOW)) for e in topic], "barrier_gap", NOW)
    assert es.mark_merged(topic, "tech", since=NOW - timedelta(days=8)) == 1
    listed = {e["id"] for e in es.list_events(board="tech")}
    assert single.id not in listed and topic[0].id in listed and len(listed) == 2
    kept = es.get_event(single.id)  # still reachable by link, verdict intact
    assert kept["merged_into"] == topic[0].id and kept["llm"]["headline_zh"] == "Claude 封号加码"
    # produced on its own again by a later run → visible again
    es.save_events([(single, lens.score(single, now=NOW))], "barrier_gap", NOW)
    assert es.get_event(single.id)["merged_into"] is None


def test_pipeline_folds_earlier_single_posts_into_the_theme():
    store, sink = Store(), ListSink()
    first = it(1, "Claude 又开始大规模封号了", hours_ago=3)
    run(cfg(), since=timedelta(hours=48), sources=[FakeSource("x", [first])], sinks=[sink], store=store, now=NOW - timedelta(hours=60))
    es = EventStore(store)
    assert [e["canonical_key"] for e in es.list_events(board="tech")] == ["e.test/x/1"]
    later = [it(2, "Anthropic 风控收紧，付费老用户也被秒封"), it(3, "@x 在中国用claude是真的会被封号的")]
    stats = run(cfg(), since=timedelta(hours=48), sources=[FakeSource("x", later)], sinks=[sink], store=store, now=NOW)
    listed = es.list_events(board="tech")
    assert [e["canonical_key"] for e in listed] == ["topic:claude-ban"]
    assert len(listed[0]["items"]) == 3 and listed[0]["title"] == "话题：Claude 封号/风控收紧（3 条讨论）"
    assert stats["merged_into_topics"] == 1
