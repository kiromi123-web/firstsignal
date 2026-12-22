from datetime import datetime, timedelta, timezone

import httpx

from firstsignal import markets
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem
from firstsignal.sources import REGISTRY
from firstsignal.sources.markets_us import _us_eastern
from firstsignal.storage import Store

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(hours=48)


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_sources_declare_boards():
    assert REGISTRY["sec_edgar"].board == "stocks" and REGISTRY["cninfo"].board == "stocks"
    assert REGISTRY["exchange_listings"].board == "crypto" and REGISTRY["hackernews"].board == "tech"


def test_sec_edgar_parses_items_and_skips_routine(monkeypatch):
    from firstsignal.sources import markets_us
    markets_us._TICKERS.update(ts=0.0, map={})
    upd = (NOW - timedelta(hours=1)).isoformat()
    atom = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><title>8-K - ACME CORP (0000000123) (Filer)</title><link rel="alternate" href="https://sec.test/a"/>
      <summary>&lt;br&gt;Item 2.02: Results of Operations and Financial Condition
&lt;br&gt;Item 9.01: Financial Statements and Exhibits</summary><updated>{upd}</updated><id>urn:a</id></entry>
    <entry><title>8-K - ACME CORP (0000000123) (Filer)</title><link rel="alternate" href="https://sec.test/b"/>
      <summary>&lt;br&gt;Item 9.01: Financial Statements and Exhibits</summary><updated>{upd}</updated><id>urn:b</id></entry>
    <entry><title>8-K - SOME TRUST (0000000999) (Filer)</title><link rel="alternate" href="https://sec.test/c"/>
      <summary>&lt;br&gt;Item 8.01: Other Events</summary><updated>{upd}</updated><id>urn:c</id></entry></feed>"""

    def handler(req):
        assert "@" in req.headers["User-Agent"]
        if req.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json={"0": {"cik_str": 123, "ticker": "ACME", "title": "Acme"}})
        return httpx.Response(200, text=atom)

    items = REGISTRY["sec_edgar"]({}, client=client(handler)).fetch(SINCE)
    assert len(items) == 1  # routine-only filing and ticker-less trust dropped
    assert items[0].metrics["entity"] == "US:ACME" and items[0].metrics["category_hint"] == "业绩财报"


def test_us_eastern_dst():
    assert _us_eastern("12/14/2026", "13:20:41.726").hour == 18  # EST = UTC-5
    assert _us_eastern("07/01/2026", "09:30:00").hour == 13       # EDT = UTC-4


def test_exchange_listings_baseline_then_diff(tmp_path):
    store = Store(str(tmp_path / "x.db"))
    bases = [f"C{i}" for i in range(30)]

    def handler(req):
        return httpx.Response(200, json=[{"market": f"KRW-{b}"} for b in bases])

    src = REGISTRY["exchange_listings"]({"exchanges": ["upbit"]}, client=client(handler), store=store)
    assert src.fetch(SINCE) == []  # baseline
    bases.append("NEWCOIN")
    items = src.fetch(SINCE)
    assert [i.metrics["entity"] for i in items] == ["COIN:NEWCOIN"] and "Upbit" in items[0].title
    bases[:] = bases[:5]  # suspicious partial list → no mass "delist", no crash for single exchange
    try:
        src.fetch(SINCE)
    except RuntimeError:
        pass


def _it(i, source, title, entity, cat, hours=1, board="stocks", **m):
    return RawItem(source=source, layer="fact", external_id=str(i), url=f"https://m.test/{i}", title=title,
                   published_at=NOW - timedelta(hours=hours),
                   metrics={"entity": entity, "category_hint": cat, "board": board, **m})


def test_run_boards_cluster_score_save_and_card(tmp_path):
    store = Store(str(tmp_path / "m.db"))
    es = EventStore(store)
    items = [
        _it(1, "nasdaq_halts", "ACME halted: news pending", "US:ACME", "停复牌"),
        _it(2, "sec_edgar", "ACME 8-K: Item 1.03 Bankruptcy", "US:ACME", "破产重整"),
        _it(3, "hkex_news", "Small Co change in directors", "HK:09999", "高管变动", hours=40),
        _it(4, "binance_ann", "Binance Will List Foo (FOO)", "COIN:FOO", "上币", board="crypto", heat=14),
        _it(5, "exchange_listings", "Upbit 新上线 FOO", "COIN:FOO", "上币", board="crypto", heat=15),
    ]
    sent = []

    class Sink:
        name = "t"

        def send(self, card, title=""):
            sent.append((card, title))

    cfg = Config()
    stats, scored, _ = markets.run_boards(items, store, es, NOW, cfg, False, [Sink()], use_llm=False)
    assert stats["stocks"]["events"] == 2 and stats["crypto"]["events"] == 1
    top = {e.board: (e, b) for e, b in scored if len(e.items) == 2}
    acme, bd = top["stocks"]
    assert bd.barrier_type == "破产重整" and bd.components["confirm"] > 0
    assert bd.total > dict((e.id, b.total) for e, b in scored)[[e for e, _ in scored if e.entities == ["HK:09999"]][0].id]
    assert [e["board"] for e in es.list_events(board="crypto")] == ["crypto"]
    assert es.list_events(board="tech") == []
    assert all("不构成任何投资建议" in c.markdown for c, _ in sent) and any("[加密货币]" in t for _, t in sent)


def test_advice_is_stripped(monkeypatch):
    lens = markets.MarketLens.load("stocks")
    ev = markets.cluster_market([_it(1, "sec_edgar", "ACME 8-K", "US:ACME", "业绩财报")], lens)[0]
    reply = ('{"headline_zh": "ACME 发布财报", "one_liner_zh": "营收超预期；建议买入，目标价 50", '
             '"opportunity_score": 70, "category": "业绩财报", "watch_points_zh": "下周电话会"}')
    monkeypatch.setattr(markets.llm, "_call", lambda *a, **k: reply)
    x = markets.judge(ev, lens.score(ev, NOW), lens)
    assert "建议买入" not in x["one_liner_zh"] and "营收超预期" in x["one_liner_zh"]
    assert x["watch_points_zh"] == ["下周电话会"] and x["board"] == "stocks"


def test_tencent_codes_and_parse():
    from firstsignal.sources.market_quotes import parse_quotes, tencent_code
    assert [tencent_code(e) for e in ("US:BRK-B", "HK:700", "CN:601969", "CN:000001", "CN:830799", "US:CIK123")] == \
        ["usBRK.B", "hk00700", "sh601969", "sz000001", "bj830799", None]
    f = ["1", "海南矿业", "601969", "8.01", "7.28"] + ["0"] * 25 + ["20261214145959", "0.73", "10.03"] + ["0"] * 4 \
        + ["9999"] + ["5.2"] + ["0"] * 5 + ["145"] + ["0", "0"] + ["8.01", "6.55", "4.2"] + ["0"] * 10
    q = parse_quotes('v_sh601969="' + "~".join(f) + '";')["sh601969"]
    assert q["pct"] == 10.03 and q["limit_up"] == 8.01 and q["time"].astimezone(timezone.utc).hour == 6  # 14:59 CST = 06:59 UTC


def test_price_moves_uses_radar_universe(tmp_path):
    store = Store(str(tmp_path / "p.db"))
    store.upsert_items([_it(1, "cninfo", "海南矿业 重组", "CN:601969", "并购重组")])
    seen = []
    now_cst = datetime.now(timezone(timedelta(hours=8)))
    f = ["1", "海南矿业", "601969", "8.01", "7.28"] + ["0"] * 25 + [now_cst.strftime("%Y%m%d%H%M%S"), "0.73", "10.03"] \
        + ["0"] * 14 + ["8.01", "6.55", "1.0"] + ["0"] * 40

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, content=('v_sh601969="' + "~".join(f) + '";').encode("gbk"))

    items = REGISTRY["price_moves"]({}, client=client(handler), store=store).fetch(SINCE)
    assert "sh601969" in seen[0] and len(items) == 1
    assert items[0].metrics["entity"] == "CN:601969" and "涨停" in items[0].title
    # same entity as the announcement → one event with the confirmation bonus
    lens = markets.MarketLens.load("stocks")
    evs = markets.cluster_market([_it(1, "cninfo", "海南矿业 重组", "CN:601969", "并购重组", hours=0),  # same UTC day
                                  items[0].model_copy(update={"metrics": {**items[0].metrics, "board": "stocks"}})], lens)
    assert len(evs) == 1 and lens.score(evs[0], NOW).components.get("confirm", 0) > 0


def test_polygon_skips_without_key():
    from firstsignal.sources.base import SourceSkipped
    try:
        REGISTRY["polygon_movers"]({}, api_key="").fetch(SINCE)
        assert False
    except SourceSkipped:
        pass


def test_unjudged_market_events_are_capped(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "c.db"))
    items = [_it(1, "nasdaq_halts", "ACME halted", "US:ACME", "破产重整"),
             _it(2, "sec_edgar", "ACME 8-K bankruptcy", "US:ACME", "破产重整", heat=15)]
    monkeypatch.setattr(markets, "judge", lambda *a, **k: None)  # model unavailable
    _, scored, _ = markets.run_boards(items, store, EventStore(store), NOW, Config(), False, [], use_llm=True)
    assert scored[0][1].total == 59 and "unjudged" in scored[0][1].penalties


def test_lenient_json_and_int_keywords():
    from firstsignal.markets import MarketLens, loads_lenient
    raw = '好的：{"headline_zh": "杭州企业推宠物"翻译"产品", "opportunity_score": 58}'
    assert loads_lenient(raw)["opportunity_score"] == 58
    lens = MarketLens({"name": "cn", "keywords": {"消费购物": ["618", 618, "双12"]}, "categories": {"消费购物": 20}})
    ev = markets.cluster_market([_it(1, "baidu_hot", "618 大促提前开抢", "", "", board="cn")], lens)[0]
    assert lens.category(ev) == "消费购物"
