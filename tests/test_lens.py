from datetime import datetime, timedelta, timezone

from firstsignal.cluster import build_event
from firstsignal.lens import Lens
from firstsignal.models import RawItem

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def item(title, text="", source="hackernews", layer="primary", hours_ago=6, **metrics):
    return RawItem(source=source, layer=layer, external_id=title[:20], url=f"https://e.test/{abs(hash(title))}",
                   title=title, text=text, published_at=NOW - timedelta(hours=hours_ago), metrics=metrics)


def ev(*items):
    return build_event("k", list(items))


LENS = Lens.load()


def test_barrier_example_beats_plain():
    barrier = ev(item("Waitlist only, US-only beta, $12k MRR, self-host with docker", points=80))
    plain = ev(item("A new JavaScript date library", points=80))
    b, p = LENS.score(barrier, now=NOW), LENS.score(plain, now=NOW)
    assert b.total > p.total + 20
    assert b.components["barrier"] == 20 and b.components["evidence"] == 16
    assert b.barrier_type == "访问门槛"
    assert p.barrier_type == "无"
    assert any("访问门槛" in r for r in b.reasons)


def test_risk_words_are_a_tag_not_a_drop_or_a_penalty():
    # until 2026-12-20 a severe word dropped the event and a flagged one took 4 points off
    for text in ("Cracked API keys for sale, stolen accounts", "跑分平台日入过万", "Bypass the waitlist with account sharing"):
        bd = LENS.score(ev(item(text)), now=NOW)
        assert bd is not None and bd.components["risk"] == 10
        assert any(r.startswith("风险标签：") and r.endswith("（标签，不扣分）") for r in bd.reasons)
    bd = LENS.score(ev(item("Bypass the waitlist with account sharing")), now=NOW)
    assert bd.hits["risk_flagged"] == ["bypass", "account sharing"]   # still there for the how-to brief gate


def test_late_signal_penalty_capped():
    bd = LENS.score(ev(item("Course: tutorial to make $ passive income side hustle, get rich")), now=NOW)
    assert bd.penalties["late_signal"] == -20


def test_word_boundaries():
    bd = LENS.score(ev(item("Clicking an array of clients")), now=NOW)
    assert not bd.hits["operation_barrier"] and not bd.hits["money_evidence"]


def test_policy_watch_classified_as_policy_change():
    it = item("Anthropic Countries 页面变更", "+Entities that are Chinese-controlled ...",
              source="policy_watch", layer="fact", keyword_hits={"chinese-controlled": 1})
    bd = LENS.score(ev(it), now=NOW)
    assert bd.barrier_type == "政策变化" and bd.components["barrier"] >= 14


def test_freshness_and_zh_bonus():
    fresh = LENS.score(ev(item("Tool X", hours_ago=2)), now=NOW)
    old = LENS.score(ev(item("Tool X", hours_ago=24 * 20)), now=NOW)
    zh = LENS.score(ev(item("工具 X", hours_ago=2)), now=NOW)
    assert fresh.components["freshness"] == 25
    assert old.components["freshness"] == 5
    assert zh.components["freshness"] == 20


def test_github_velocity_uses_store_then_fallback():
    from firstsignal.storage import Store

    gh = item("acme/tool: thing", source="github", layer="fact", hours_ago=48, stars=200)
    gh = gh.model_copy(update={"external_id": "acme/tool"})
    fallback = LENS.score(ev(gh), now=NOW)
    assert fallback.components["velocity"] == 7.5  # 100 stars/day
    store = Store()
    store.add_snapshot("gh:acme/tool", "stars", 0, NOW - timedelta(hours=24))
    store.add_snapshot("gh:acme/tool", "stars", 400, NOW)
    assert LENS.score(ev(gh), store=store, now=NOW).components["velocity"] == 15


def test_no_gap_signal_penalty():
    plain = LENS.score(ev(item("A painted city at sunset", "pretty", points=300)), now=NOW)
    gap = LENS.score(ev(item("Invite only beta", "waitlist", points=300)), now=NOW)
    assert plain.penalties == {"no_gap_signal": -15} and plain.barrier_type == "无"
    assert "no_gap_signal" not in gap.penalties and gap.total > plain.total + 15


def test_bare_dollar_is_not_money_evidence():
    for t in ["Pricing starts at $ per seat", "Costs $5 a month", "Use $PATH in your shell"]:
        assert not LENS.hits(ev(item(t)))["money_evidence"], t
    for t, want in [("Hit $12k MRR", "$12k"), ("Made $1,200 last week", "$1,200"),
                    ("We crossed $1.5 million", "$1.5 million"), ("Got my first sale", "first sale")]:
        assert want in LENS.hits(ev(item(t)))["money_evidence"], t
