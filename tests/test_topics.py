from datetime import datetime, timezone

from firstsignal.cluster import cluster
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.topics import topic_of

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def it(i, title, source="x", layer="primary"):
    return RawItem(source=source, layer=layer, external_id=str(i), url=f"https://e.test/{source}/{i}",
                   title=title, text="", published_at=NOW, fetched_at=NOW, metrics={})


def test_topic_of_single_vs_multi():
    assert topic_of("6.3 astra is wild") == "gpt-6.3-astra"
    assert topic_of("Tested Gemini 4 Neon against GPT 6.3 Astra") is None
    assert topic_of("Hit $12k MRR") is None


def test_same_model_posts_merge_into_one_topic_with_region_barrier():
    evs = cluster([it(1, "GPT-6.3 Astra is a beast at video"), it(2, "看看这个 GPT 6.3 Astra 作品"),
                   it(3, "不降智 GPT 6.3，高稳定中转", "v2ex", "zh"), it(4, "Show HN: Astra-like tool", "hackernews"),
                   it(5, "Unrelated indie launch")])
    topic = [e for e in evs if e.canonical_key.startswith("topic:")]
    assert len(topic) == 1 and len(topic[0].items) == 3 and topic[0].canonical_key == "topic:gpt-6.3-astra"
    assert topic[0].title.startswith("话题：GPT 6.3 Astra")
    bd = Lens.load().score(topic[0], now=NOW)
    assert bd.barrier_type == "访问门槛" and any("不对国内" in r for r in bd.reasons)
    assert any(r.startswith("热度：") for r in bd.reasons)


def test_account_farming_words_are_risk_flagged():
    bd = Lens.load().score(cluster([it(9, "GPT 6.3 中转 Plus 日抛号 子母号 便宜出", "x")])[0], now=NOW)
    assert "日抛号" in bd.hits["risk_flagged"] and any("日抛号" in r for r in bd.reasons)
    assert bd.components["risk"] == 10                                   # a tag, not points (2026-12-20)
