from datetime import datetime, timedelta, timezone

from firstsignal.cluster import build_event
from firstsignal.lens import Lens
from firstsignal.models import RawItem, ScoreBreakdown
from firstsignal.pipeline import triage_order
from firstsignal.sources.policy_watch import DEFAULT_PAGES

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
LENS = Lens.load()


def pair(source, rule, key=None, n=[0]):
    n[0] += 1
    it = RawItem(source=source, layer="primary", external_id=f"id{n[0]}", url=f"https://e.test/{n[0]}",
                 title=f"t{n[0]}", text="", published_at=NOW - timedelta(hours=1), metrics={})
    ev = build_event(key or f"k{n[0]}", [it])
    return ev, ScoreBreakdown(components={}, penalties={}, total=rule, reasons=[], barrier_type="无", hits={})


def test_triage_prefers_high_yield_sources_at_equal_rule_score():
    hn, x, gh = pair("hackernews", 40), pair("x", 40), pair("github", 40)
    order = [ev.first_source for ev, _ in triage_order([hn, gh, x], budget=3)]
    assert order[0] == "x"
    assert [ev.first_source for ev, _ in triage_order([hn, gh, x], budget=1)] == ["x"]


def test_triage_prior_only_reorders_and_never_beats_a_clearly_stronger_event():
    strong_hn, weak_x = pair("hackernews", 60), pair("x", 40)
    assert triage_order([weak_x, strong_hn], budget=1)[0][0].first_source == "hackernews"
    assert strong_hn[1].total == 60 and weak_x[1].total == 40  # scores untouched


def test_triage_topic_events_use_the_topic_prior():
    topic = pair("hackernews", 40, key="topic:some-model")
    x = pair("x", 42)
    assert triage_order([x, topic], budget=1)[0][0].canonical_key == "topic:some-model"


def test_triage_reserves_a_slice_for_plain_rule_order():
    # ten x events at 30 would fill the whole queue on priority alone; the github event at 35
    # has the best rule score among the leftovers and must still get one of the reserved slots.
    xs = [pair("x", 30) for _ in range(10)]
    gh = pair("github", 35)
    picked = triage_order(xs + [gh], budget=5)
    assert len(picked) == 5
    assert sum(ev.first_source == "x" for ev, _ in picked) == 4
    assert picked[-1][0].first_source == "github"


def test_triage_budget_edges():
    a = pair("x", 30)
    assert triage_order([a], budget=0) == []
    assert triage_order([], budget=5) == []
    assert len(triage_order([a], budget=5)) == 1
    many = [pair("x", 30 + i) for i in range(8)]
    ids = [ev.id for ev, _ in triage_order(many, budget=6)]
    assert len(ids) == len(set(ids)) == 6


def test_listing_asking_price_is_not_revenue_but_stated_revenue_still_counts():
    def hits(title, text=""):
        it = RawItem(source="rss", layer="primary", external_id=title[:20], url="https://e.test/l",
                     title=title, text=text, published_at=NOW - timedelta(hours=2), metrics={})
        return LENS.score(build_event("k", [it]), now=NOW).hits["money_evidence"]

    assert hits("For Sale - $3,000 USD : FlightMap.live") == []
    assert "mrr" in hits("For Sale - $3,000 USD : FlightMap.live", "Currently at $400 MRR with 30 paying customers")


def test_policy_pages_cover_region_and_payment_pages_without_duplicates():
    urls = [p["url"] for p in DEFAULT_PAGES]
    assert len(urls) == len(set(urls)) >= 20
    assert all(u.startswith("https://") and p["name"] for u, p in zip(urls, DEFAULT_PAGES))
    for must in ("stripe.com/global", "supported-countries", "where-can-i-access-claude"):
        assert any(must in u for u in urls), must
