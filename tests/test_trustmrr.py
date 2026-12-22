"""TrustMRR: verified revenue from the public discovery endpoint, one item per startup."""

from datetime import datetime, timedelta, timezone

import httpx

from firstsignal.lens import Lens
from firstsignal.cluster import cluster
from firstsignal.sources import REGISTRY
from firstsignal.storage import Store

SINCE = datetime.now(timezone.utc) - timedelta(hours=48)


def startup(slug, usd, **kw):
    return {"name": slug.title(), "slug": slug, "description": "AI menu translator for small restaurants", "website": f"https://{slug}.example",
            "paymentProvider": "stripe", "category": "SaaS", "stealthMode": False,
            "revenue": {"last30Days": usd, "mrr": 900, "total": usd + 50}, **kw}


def test_keeps_small_real_products_once(tmp_path):
    data = {"fastestGrowingStartups": [startup("menuly", 3002.3), startup("giant", 7_000_000), startup("hidden", 900, stealthMode=True)],
            "recentlyAddedStartups": [startup("menuly", 3002.3), startup("empty", 0), startup("mute", 500, description=None),
                                      startup("../admin", 500)]}
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == "/api/ai/discovery":
            return httpx.Response(200, json=data)
        return httpx.Response(200, text="## Profile\n\n- Name: Menuly\n- Founded date: 2026-11-09\n- Target audience: restaurant owners\n")

    store = Store(str(tmp_path / "t.db"))
    src = REGISTRY["trustmrr"]({"every_hours": 0, "pause_seconds": 0}, store=store,
                               client=httpx.Client(transport=httpx.MockTransport(handler)))
    items = src.fetch(SINCE)
    assert [i.external_id for i in items] == ["menuly"]
    it = items[0]
    assert "$3,002 verified revenue" in it.title and "Founded 2026-11-09" in it.text and "restaurant owners" in it.text
    assert it.metrics["revenue_30d"] == 3002 and it.metrics["linked_url"] == "https://menuly.example"
    assert seen == ["/api/ai/discovery", "/startup/menuly.md"]
    assert src.fetch(SINCE) == []  # numbers move every hour, the lead is reported once
    ev = cluster(items)
    assert len(ev) == 1 and Lens.load().score(ev[0]).total >= 25  # reaches the model judge


def test_unreadable_profile_still_gives_the_lead_and_cadence_holds(tmp_path):
    def handler(req):
        return httpx.Response(200, json={"recentlyAddedStartups": [startup("menuly", 400)]}) if "discovery" in req.url.path else httpx.Response(500)

    src = REGISTRY["trustmrr"]({}, store=Store(str(tmp_path / "t.db")), client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert len(src.fetch(SINCE)) == 1
    assert src.fetch(SINCE) == []
