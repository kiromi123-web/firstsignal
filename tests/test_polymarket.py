"""Polymarket source: what is kept, where it is routed, and how the boards treat it."""

import json
from datetime import datetime, timedelta, timezone

import httpx

from firstsignal import markets
from firstsignal.models import RawItem
from firstsignal.sources.polymarket import PRICE_RE, PolymarketSource, board_and_entity, heat

NOW = datetime.now(timezone.utc)


def _market(q, price, delta=None, vol=0.0, closed=False):
    return {"question": q, "outcomePrices": json.dumps([str(price), str(1 - price)]), "oneDayPriceChange": delta,
            "volume24hr": vol, "closed": closed}


def _event(eid, title, tags, start_hours_ago=1000.0, liquidity=5000.0, mkts=(), vol=0.0):
    return {"id": eid, "slug": f"slug-{eid}", "title": title, "description": "Resolves per official source.",
            "startDate": (NOW - timedelta(hours=start_hours_ago)).isoformat(), "endDate": "2027-01-01T00:00:00Z",
            "liquidity": liquidity, "volume24hr": vol, "volume": vol * 10, "tags": [{"label": t} for t in tags],
            "markets": list(mkts)}


EVENTS = [
    _event(1, "Next general-purpose Gemini model released by...?", ["AI", "Tech"], start_hours_ago=5,
           mkts=[_market("Gemini 4 by March?", 0.4)]),
    _event(2, "Will GameStop acquire eBay by...?", ["Finance"], start_hours_ago=10, liquidity=2100),
    _event(3, "Will Starbucks acquire Chipotle in 2027?", ["Economy"], start_hours_ago=3, liquidity=104),  # no money behind it
    _event(4, "Bitcoin Up or Down - 12:35AM ET", ["Crypto", "Up or Down", "Recurring"], start_hours_ago=1),
    _event(5, "NVIDIA above Jensen-return close ($165.05) by...?", ["Business"], start_hours_ago=2),       # price bet
    _event(6, "Fed Decision in January?", ["Fed", "Economy"], vol=1_300_000,
           mkts=[_market("Will the Fed increase interest rates by 25 bps?", 0.82, 0.05, 900_000),
                 _market("No change?", 0.15, -0.02, 300_000)]),
    _event(7, "Will Cashmere launch a token by December 31, 2026?", ["Crypto", "token launch"], vol=3100,
           mkts=[_market("Will Cashmere launch a token by December 31, 2026?", 0.97, 0.27, 3045)]),
    _event(8, "Old quiet market", ["Business"], mkts=[_market("Something?", 0.5, 0.20, 500)]),               # thin volume
    _event(9, "Will XRP dip to $0.60 by December 31?", ["Crypto"],
           mkts=[_market("Will XRP dip to $0.60 by December 31?", 0.14, -0.09, 5524)]),                    # price bet
]


def _client(fail_tags=()):
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.startswith("/tags/slug/"):
            slug = path.rsplit("/", 1)[1]
            return httpx.Response(500) if slug in fail_tags else httpx.Response(200, json={"id": slug})
        assert path == "/events" and req.url.params["closed"] == "false"
        return httpx.Response(200, json=EVENTS if req.url.params["tag_id"] == "ai" else [])
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_new_markets_and_moves_are_kept_and_noise_dropped():
    items = PolymarketSource({"tags": ["ai", "tech"]}, client=_client()).fetch(NOW - timedelta(hours=48))
    by_id = {i.external_id: i for i in items}
    assert set(by_id) == {"new:1", "new:2", "move:6:" + NOW.strftime("%Y%m%d"), "move:7:" + NOW.strftime("%Y%m%d")}
    gem = by_id["new:1"]
    assert gem.metrics["board"] == "tech" and gem.metrics["kind"] == "new" and "Gemini" in gem.title
    assert gem.url == "https://polymarket.com/event/slug-1" and "不是事实" in gem.text
    gme = by_id["new:2"]
    assert gme.metrics["board"] == "stocks" and gme.metrics["category_hint"] == "并购重组" and "entity" not in gme.metrics
    fed = by_id["move:6:" + NOW.strftime("%Y%m%d")]  # 5 points on $900k counts although it is under the 8-point bar
    assert fed.metrics["board"] == "stocks" and fed.metrics["category_hint"] == "宏观政策"
    assert "77% → 82% in 24h" in fed.title and fed.metrics["change_1d"] == 0.05 and fed.metrics["probability"] == 0.82
    token = by_id["move:7:" + NOW.strftime("%Y%m%d")]
    assert token.metrics["board"] == "crypto" and token.metrics["category_hint"] == "上币" and "70% → 97%" in token.title


def test_one_tag_failing_does_not_hide_the_rest_but_all_failing_raises():
    src = PolymarketSource({"tags": ["tech", "ai"]}, client=_client(fail_tags=("tech",)))
    assert len(src.fetch(NOW - timedelta(hours=48))) == 4
    try:
        PolymarketSource({"tags": ["ai"]}, client=_client(fail_tags=("ai",))).fetch(NOW)
        raise AssertionError("expected a failure")
    except RuntimeError as e:
        assert "ai" in str(e)


def test_routing_entities_price_filter_and_heat():
    assert board_and_entity("Jensen Huang out as NVIDIA CEO?", {"business", "tech"}) == ("stocks", "US:NVDA")
    assert board_and_entity("Will Stripe acquire or merge with PayPal?", {"business"}) == ("stocks", "US:PYPL")
    assert board_and_entity("Will GameStop acquire eBay?", {"finance"}) == ("stocks", "")  # two companies → no single entity
    assert board_and_entity("Will Ethereum ETF staking be approved?", {"crypto"}) == ("crypto", "COIN:ETH")
    assert board_and_entity("Best AI lab end of December?", {"ai", "tech"}) == ("tech", "")
    for q in ("Will XRP dip to $0.60 by December 31?", "What price will Bitcoin hit in December?",
              "NVIDIA above Jensen-return close ($165.05) by...?", "Largest Company end of December 2026?"):
        assert PRICE_RE.search(q), q
    for q in ("Fed Decision in January?", "Will OpenAI acquire Pinterest by...?", "Which AI companies default before 2028?"):
        assert not PRICE_RE.search(q), q
    assert heat(500) == 0 and heat(10_000) == 3.0 and heat(1_000_000, 0.1) == 11.0 and heat(1e12, 1) == 15.0


def _it(source, title, entity, hint, heat_pts=0.0):
    return RawItem(source=source, layer="fact", external_id=f"{source}:{title}", url=f"https://x.test/{source}",
                   title=title, published_at=NOW, metrics={"board": "stocks", "entity": entity, "category_hint": hint,
                                                           "heat": heat_pts})


def test_odds_are_not_a_second_confirmation_and_judge_is_told_so():
    lens = markets.MarketLens.load("stocks")
    both = markets.cluster_market([_it("sec_edgar", "NVDA 8-K", "US:NVDA", "高管变动"),
                                   _it("polymarket", "Polymarket odds moved: Jensen out?", "US:NVDA", "高管变动", 6)], lens)
    assert len(both) == 1 and len(both[0].items) == 2  # same company → one event
    bd = lens.score(both[0], NOW)
    assert "confirm" not in bd.components and bd.components["authority"] == 20 and bd.components["heat"] == 6
    two_facts = markets.cluster_market([_it("sec_edgar", "NVDA 8-K", "US:NVDA", "高管变动"),
                                        _it("price_moves", "NVDA -9%", "US:NVDA", "股价异动")], lens)
    assert lens.score(two_facts[0], NOW).components["confirm"] == 6
    assert "只代表下注者的看法" in markets._prompt(both[0], bd)
    assert "下注者" not in markets._prompt(two_facts[0], lens.score(two_facts[0], NOW))
    alone = markets.cluster_market([_it("polymarket", "Polymarket new market: Will X acquire Y?", "", "并购重组")], lens)
    assert lens.score(alone[0], NOW).components["authority"] == 8
