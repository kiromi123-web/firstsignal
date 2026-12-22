"""Funding news must not count as revenue; capital-flight posts get a risk deduction."""

from datetime import datetime, timezone

from firstsignal.cluster import cluster
from firstsignal.lens import Lens
from firstsignal.models import RawItem

NOW = datetime.now(timezone.utc)


def _event(title, text="", source="hackernews", layer="primary"):
    it = RawItem(source=source, layer=layer, external_id=title, url=f"https://x.test/{abs(hash(title))}",
                 title=title, text=text, author="a", published_at=NOW, fetched_at=NOW, metrics={})
    return cluster([it])[0]


def test_funding_amount_is_not_revenue():
    lens = Lens.load()
    funded = lens.score(_event("Perimeter Compute Raises $41M for AI Inference Hubs"), now=NOW)
    revenue = lens.score(_event("My AI tool hit $12k MRR in 5 weeks"), now=NOW)
    assert funded.components["evidence"] == 0
    assert revenue.components["evidence"] > 0
    assert any("融资" in r for r in funded.reasons)


def test_capital_flight_post_is_tagged_not_penalized():
    bd = Lens.load().score(_event("这个月赚了 32W 刀，怎么运回国", source="v2ex", layer="zh"), now=NOW)
    assert bd.components["risk"] == 10 and bd.hits["risk_flagged"] == ["运回国"]


def test_underground_bank_is_kept_with_a_tag():
    bd = Lens.load().score(_event("地下钱庄换汇渠道", source="v2ex", layer="zh"), now=NOW)
    assert bd is not None and bd.hits["risk_severe"] == ["地下钱庄"] and any("地下钱庄" in r for r in bd.reasons)
