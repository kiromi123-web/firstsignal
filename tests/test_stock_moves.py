"""Stocks board (2026-12-21): a price move with nothing that says why is a pointer, not an event.

Measured on production that day (copy taken 05:17 UTC, feed as of its last scan at 04:14): 28 of the top 40 stocks
cards held nothing but a quote (price_moves / polygon_movers), 14 of them penny, ST or no-turnover ones. Four causes,
one section each below, built from the cards and raw items of that copy (tickers, times, texts and metrics as
stored; verdicts as stored where a score is checked):
  A. amounts without a unit: Tencent's field 37 is 万元 for an A-share, 「成交额 455」 became 「成交仅 270 元」;
  B. a quote alone scored like news: WIMI +474% 70.5, *ST亿晶 at 0.53 元 60.1;
  C. the reaction was split from its announcement: Micron's 8-K at 21:02 UTC and -8% the next session, two cards;
  D. verdicts about items the event no longer held: 「MEGL 因公司行动紧急停牌」 on a card holding one quote;
  E. cards with a Nasdaq M1 notice and a quote, still on a verdict from the prompt that put any halt at 70+.
"""

import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import yaml

from firstsignal import llm, markets
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem
from firstsignal.sources import REGISTRY
from firstsignal.sources.market_quotes import money, parse_quotes, quote_text, tencent_code, upgrade
from firstsignal.sources.markets_us import HALT_REASON
from firstsignal.storage import Store

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 4, 14, 18, tzinfo=UTC)            # the copy's last scan, a Monday
LENS = markets.MarketLens.load("stocks")
# the lens before this change: the same file without its `moves` section (nothing else in it changed)
BEFORE = markets.MarketLens({k: v for k, v in yaml.safe_load(
    (markets.LENS_DIR / "stocks.yaml").read_text(encoding="utf-8")).items() if k != "moves"})


def at(day, hhmm, second=0):
    return datetime(2026, 12, day, int(hhmm[:2]), int(hhmm[3:]), second, tzinfo=UTC)


def quote(entity, name, pct, text, when, tags=""):
    """A price_moves item as PriceMovesSource stored it before this change (the text without units)."""
    market, _, ticker = entity.partition(":")
    code = tencent_code(entity)
    return RawItem(source="price_moves", layer="fact", external_id=f"{code}:{when:%Y%m%d}", url=f"https://gu.qq.com/{code}",
                   title=f"{name}（{ticker}{'.HK' if market == 'HK' else ''}）股价异动 {pct:+.2f}%{tags}", text=text,
                   published_at=when, metrics={
                       "entity": entity, "ticker": ticker, "market": market, "change_pct": pct,
                       "price": float(re.search(r"现价 ([\d.]+)", text).group(1)), "category_hint": "股价异动",
                       "heat": min(15.0, abs(pct)), "board": "stocks"})


def bar(ticker, pct, text, day):
    """A polygon_movers item as stored before this change."""
    return RawItem(source="polygon_movers", layer="fact", external_id=f"{ticker}:202612{day}",
                   url=f"https://finance.yahoo.com/quote/{ticker}", title=f"{ticker} 日线异动 {pct:+.1f}%（12-{day} 收盘）",
                   text=text, published_at=at(day, "21:00"), metrics={
                       "entity": f"US:{ticker}", "ticker": ticker, "market": "US", "change_pct": pct,
                       "category_hint": "股价异动", "heat": min(15.0, abs(pct) / 3), "board": "stocks"})


def notice(source, entity, title, cat, when, text="", **metrics):
    market, _, ticker = entity.partition(":")
    return RawItem(source=source, layer="fact", external_id=f"{source}-{ticker}-{when:%d%H%M}-{cat}", text=text or title,
                   url=f"https://m.test/{source}/{ticker}/{when:%d%H%M}/{cat}", title=title, published_at=when,
                   metrics={"entity": entity, "ticker": ticker, "market": market, "category_hint": cat, "board": "stocks", **metrics})


def halt(sym, code, when, name=""):
    return RawItem(source="nasdaq_halts", layer="fact", external_id=f"{sym}:{when:%m/%d/%Y:%H:%M:%S}",
                   url=f"https://www.nasdaqtrader.com/Trader.aspx?id=TradeHalts#{sym}",
                   title=f"{sym} {name or sym + ' Inc'} 交易暂停：{HALT_REASON.get(code, code)}（{code}，NASDAQ）", text="恢复时间未定",
                   published_at=when, metrics={"entity": f"US:{sym}", "ticker": sym, "market": "US", "halt_code": code,
                                               "resumed": False, "category_hint": "停复牌", "board": "stocks"})


# ── the raw items of the copy ──────────────────────────────────────────────────────────────────────────────────
JINKE = quote("CN:000656", "金科股份", -9.80, "现价 0.46，昨收 0.51，成交额 455，换手 0.11%", at(21, "02:02", 3), "（跌停）")
YIJING = quote("CN:600537", "*ST亿晶", -10.17, "现价 0.53，昨收 0.59，成交额 558，换手 0.89%", at(18, "01:39"), "（跌停）")
BAICHUAN = quote("CN:600681", "百川能源", 9.88, "现价 3.67，昨收 3.34，成交额 0，换手 0.0%", at(18, "01:15"), "（涨停）")
TAIJI = quote("CN:002368", "太极股份", 9.99, "现价 15.75，昨收 14.32，成交额 34056，换手 3.52%", at(21, "02:02", 3), "（涨停）")
TIANPU = quote("CN:605255", "天普股份", -9.99, "现价 41.72，昨收 46.35，成交额 1689，换手 0.3%", at(21, "02:02", 5), "（跌停）")
XUNCE = quote("HK:03317", "迅策", 25.91, "现价 58.8，昨收 46.7，成交额 547261593，换手 0.0%", at(21, "01:47", 3))
ORBUS = quote("HK:06929", "业聚医疗", 62.37, "现价 6.17，昨收 3.8，成交额 51151190，换手 0.0%", at(17, "01:55"))
KOPI = quote("HK:01869", "猫屎咖啡控股", 10.00, "现价 0.022，昨收 0.02，成交额 24670，换手 0.0%", at(18, "05:10", 48))
HODO = quote("US:HODO", "House Of Doge Inc.", 46.34, "现价 0.006，昨收 0.004，成交额 509，换手 0.11%", at(18, "14:43"))
GPUS = quote("US:GPUS", "Hyperscale Data, Inc.", 13.51, "现价 0.14，昨收 0.123，成交额 2374664，换手 6.77%", at(18, "18:31"))
WFF = quote("US:WFF", "Wf Holding Limited", 33.85, "现价 0.696，昨收 0.52，成交额 91658965，换手 129.42%", at(18, "15:24"))
MEGL = quote("US:MEGL", "智富", -9.60, "现价 13.0，昨收 14.38，成交额 119299，换手 1.18%", at(17, "15:11"))
KMX = quote("US:KMX", "车美仕", 13.90, "现价 56.29，昨收 49.42，成交额 421795304，换手 5.31%", at(17, "15:11", 59))
MU = quote("US:MU", "美光科技", -8.01, "现价 790.91，昨收 859.81，成交额 26142518288，换手 2.93%", at(18, "15:25", 20))
MEI = quote("US:MEI", "Methode Electronics, Inc.", 9.35, "现价 8.54，昨收 7.81，成交额 5571971，换手 1.77%", at(18, "15:25", 14))
DCX = quote("US:DCX", "Digital Currency X Technology Inc.", -15.86, "现价 0.12，昨收 0.143，成交额 201850，换手 23.75%", at(17, "21:00", 1))
AVRX = quote("US:AVRX", "Avere Therapeutics, Inc.", -8.19, "现价 18.5，昨收 20.15，成交额 2512338，换手 0.74%", at(15, "14:57"))
WIMI = quote("US:WIMI", "微美全息", 473.93, "现价 2.29，昨收 0.399，成交额 357868409，换手 1170.27%", at(17, "21:00", 1))
WIMI_BAR = bar("WIMI", 473.93, "收盘 2.29，成交额约 $492.7M", 17)
OCC_BAR = bar("OCC", 59.75, "收盘 12.86，成交额约 $111.8M", 17)
CABO = quote("US:CABO", "Cable One, Inc.", 50.61, "现价 3.78，昨收 2.51，成交额 31489131，换手 9.2%", at(18, "15:25"))
NVDA = quote("US:NVDA", "英伟达", 11.75, "现价 137.77，昨收 123.28，成交额 53110000000，换手 1.63%", at(17, "15:11"))

MU_8K = notice("sec_edgar", "US:MU", "MU MICRON TECHNOLOGY INC 8-K: Item 2.02 Results of Operations and Financial Condition",
               "业绩财报", at(17, "21:02"), form="8-K")
MEI_8K = notice("sec_edgar", "US:MEI", "MEI METHODE ELECTRONICS INC 8-K: Item 1.01 Entry into a Material Definitive Agreement",
                "重大合同", at(17, "11:40", 5), form="8-K")
TIANPU_ANN = [notice("cninfo", "CN:605255", "天普股份（605255）天普股份关于公司实际控制人收到行政监管措施决定书的公告", "并购重组", at(18, "13:25", 19)),
              notice("cninfo", "CN:605255", "天普股份（605255）天普股份关于公司及相关方收到《行政处罚事先告知书》的公告", "监管处罚", at(18, "13:25", 19))]
XUNCE_ANN = notice("hkex_news", "HK:03317", "XUNCE（03317.HK）Change in Directors or of Important Executive Functions", "高管变动", at(18, "10:46"))
ORBUS_ANN = [notice("hkex_news", "HK:06929", "ORBUSNEICH（06929.HK）Announcement by Offeree Company under the Takeovers Code", "并购重组", at(17, "00:00")),
             notice("hkex_news", "HK:06929", "ORBUSNEICH（06929.HK）Resumption：Exchange Notice - Resumption Of Trading", "停复牌", at(17, "00:46"))]
MEGL_M1 = halt("MEGL", "M1", at(17, "01:56"), "Magic Emp Glb Ltd Ord A")
DCX_M1 = halt("DCX", "M1", at(18, "01:56"), "Digital Currency X Tec Cl A OS")
AVRX_M1 = halt("AVRX", "M1", at(14, "01:56"))
GPUS_T3 = halt("GPUS", "T3", at(18, "17:57"), "Hyperscale Data, Inc. Common Stock")


def up(*items):
    return [upgrade(i) for i in items]


def event(items, lens=LENS):
    (ev,) = markets.cluster_market(list(items), lens)
    return ev


# ── A. amounts carry their unit ────────────────────────────────────────────────────────────────────────────────

def tencent(code, name, price, prev, when, pct, amount, turnover, limit_down=""):
    f = [""] * 60
    f[0], f[1], f[2], f[3], f[4], f[30], f[32], f[37], f[38], f[48] = \
        "1", name, code[2:], str(price), str(prev), when, str(pct), str(amount), str(turnover), str(limit_down)
    return f'v_{code}="' + "~".join(f) + '";'


def test_tencent_field_37_is_wan_yuan_for_a_shares_and_the_currency_for_hk_and_us(tmp_path):
    """The three quotes checked live on 2026-12-21: 金科股份 0.46 × 98,234 手 × 100 = 452 万元, field 37 = "452"."""
    now = datetime.now(UTC)
    cst, est = now.astimezone(timezone(timedelta(hours=8))), now - timedelta(hours=6)
    lines = (tencent("sz000656", "金科股份", 0.46, 0.51, cst.strftime("%Y%m%d%H%M%S"), -9.80, 452, 0.11, limit_down=0.46)
             + tencent("hk03317", "迅策", 59.8, 46.7, cst.strftime("%Y/%m/%d %H:%M:%S"), 28.05, 544758648, 0)
             + tencent("usKMX", "车美仕", 56.29, 49.42, est.strftime("%Y-%m-%d %H:%M:%S"), 13.90, 392344235, 5.31))
    q = parse_quotes(lines)
    assert (q["sz000656"]["amount"], q["hk03317"]["amount"], q["usKMX"]["amount"]) == (4520000.0, 544758648.0, 392344235.0)
    store = Store(str(tmp_path / "q.db"))
    store.upsert_items([notice("cninfo", e, "公告", "其他披露", now - timedelta(hours=3)) for e in ("CN:000656", "HK:03317", "US:KMX")])
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=lines.encode("gbk"))))
    cn, hk, us = sorted(REGISTRY["price_moves"]({}, client=client, store=store).fetch(now - timedelta(hours=48)),
                        key=lambda i: i.metrics["market"])
    assert cn.title == "金科股份（000656）股价异动 -9.80%（跌停）"
    assert cn.text == "现价 0.46 元，昨收 0.51 元，成交额 452 万元，换手 0.11%"          # was: 成交额 452 → 「成交仅 270 元」
    assert hk.text == "现价 59.8 港元，昨收 46.7 港元，成交额 5.448 亿港元"               # field 38 is 0 for HK: no 「换手 0.0%」
    assert us.text == "现价 56.29 美元，昨收 49.42 美元，成交额 3.923 亿美元，换手 5.31%"
    assert [(i.metrics["amount"], i.metrics["currency"], i.metrics.get("turnover_pct"), i.metrics["name"]) for i in (cn, hk, us)] == [
        (4520000.0, "CNY", 0.11, "金科股份"), (544758648.0, "HKD", None, "迅策"), (392344235.0, "USD", 5.31, "车美仕")]
    assert (cn.metrics["price"], cn.metrics["change_pct"], cn.metrics["category_hint"]) == (0.46, -9.8, "股价异动")
    assert all(upgrade(i) is i for i in (cn, hk, us))                     # what the source writes now needs no reading back
    store.close()


def test_polygon_movers_state_dollar_volume_in_text_and_metrics():
    days = iter([[{"T": "WIMI", "c": 2.29, "v": 215152838}], [{"T": "WIMI", "c": 0.399, "v": 1000}]])
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"results": next(days)})))
    (it,) = REGISTRY["polygon_movers"]({}, client=client, api_key="k").fetch(datetime.now(UTC) - timedelta(hours=48))
    assert it.text == "收盘 2.29 美元，成交额约 4.927 亿美元"                # was: 收盘 2.29，成交额约 $492.7M
    assert (it.metrics["amount"], it.metrics["currency"], it.metrics["price"]) == (492699999.02, "USD", 2.29)
    assert LENS.quote_band(it.model_copy(update={"metrics": {**it.metrics, "board": "stocks"}})) == "extreme"


def test_amounts_are_written_in_the_unit_a_reader_uses():
    assert [money(v, "CNY") for v in (340, 4550000, 340560000, 2889470000)] == ["340 元", "455 万元", "3.406 亿元", "28.89 亿元"]
    assert (money(24670, "HKD"), money(509, "USD"), money(26142518288, "USD")) == ("2.467 万港元", "509 美元", "261.4 亿美元")
    assert quote_text("CN", 3.67, 3.34, 0.0, 0.0) == "现价 3.67 元，昨收 3.34 元，成交额 0（尚无成交）"
    assert quote_text("US", 13.0, 14.38) == "现价 13 美元，昨收 14.38 美元"   # no amount known: none stated


@pytest.mark.parametrize("item, text, amount, currency", [
    (JINKE, "现价 0.46 元，昨收 0.51 元，成交额 455 万元，换手 0.11%", 4550000.0, "CNY"),
    (TAIJI, "现价 15.75 元，昨收 14.32 元，成交额 3.406 亿元，换手 3.52%", 340560000.0, "CNY"),
    (BAICHUAN, "现价 3.67 元，昨收 3.34 元，成交额不足 1 万元", 0.0, "CNY"),            # the 09:15 call auction: nothing traded
    (XUNCE, "现价 58.8 港元，昨收 46.7 港元，成交额 5.473 亿港元", 547261593.0, "HKD"),
    (KOPI, "现价 0.022 港元，昨收 0.02 港元，成交额 2.467 万港元", 24670.0, "HKD"),
    (HODO, "现价 0.006 美元，昨收 0.004 美元，成交额 509 美元，换手 0.11%", 509.0, "USD"),
    (KMX, "现价 56.29 美元，昨收 49.42 美元，成交额 4.218 亿美元，换手 5.31%", 421795304.0, "USD"),
    (WIMI_BAR, "收盘 2.29 美元，成交额约 4.927 亿美元", 492700000.0, "USD"),
])
def test_stored_items_are_read_with_the_unit_their_market_implies(item, text, amount, currency):
    new = upgrade(item)
    assert (new.text, new.metrics["amount"], new.metrics["currency"]) == (text, amount, currency)
    assert new.metrics["change_pct"] == item.metrics["change_pct"] and new.title == item.title and upgrade(new) is new
    assert item.text != new.text and "amount" not in item.metrics       # a copy: the stored item is as it was


def test_upgrade_leaves_everything_else_alone():
    assert upgrade(MU_8K) is MU_8K
    odd = JINKE.model_copy(update={"text": "现价未知"})
    assert upgrade(odd) is odd                                           # not the old form: nothing is guessed
    assert upgrade(upgrade(JINKE)).metrics["name"] == "金科股份" and upgrade(WIMI_BAR).metrics["price"] == 2.29


# ── B. a quote with nothing that says why ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("item, band", [
    (YIJING, "routine"),     # *ST, and 0.53 元
    (JINKE, "routine"),      # under 1 元
    (BAICHUAN, "routine"),   # nothing traded
    (TAIJI, "ordinary"), (TIANPU, "ordinary"),   # a locked limit-down on ¥17M is not routine
    (HODO, "routine"), (GPUS, "routine"), (WFF, "routine"),   # US penny stocks, whatever the turnover ($91.7M)
    (MEGL, "routine"),       # $13, on $119k
    (KOPI, "routine"),       # HK$24,670
    (XUNCE, "ordinary"),     # +26% on HK$547M: big, not extreme
    (ORBUS, "ordinary"),     # +62% on HK$51M: under the turnover floor
    (WIMI, "extreme"), (WIMI_BAR, "extreme"), (OCC_BAR, "extreme"),
    (CABO, "ordinary"),      # +50.6% on $31M: the nearest miss
    (NVDA, "ordinary"), (KMX, "ordinary"), (MU, "ordinary"), (AVRX, "ordinary"),
])
def test_bands_on_the_real_quotes(item, band):
    assert LENS.quote_band(upgrade(item)) == band
    ev = event(up(item))
    assert LENS.move(ev) == (band, True) and LENS.move_stamp(ev) == "lone"
    assert LENS.move_cap(ev) == {"routine": 20.0, "ordinary": 49.0, "extreme": 59.0}[band] == LENS.ceiling(ev)


def test_thresholds_come_from_the_lens_file():
    spec = yaml.safe_load((markets.LENS_DIR / "stocks.yaml").read_text(encoding="utf-8"))["moves"]
    assert (spec["routine"]["cap"], spec["ordinary"]["cap"], spec["extreme"]["cap"]) == (20, 49, 59)   # 59 < push line 60, 49 < candidate 50
    assert spec["sources"] == ["price_moves", "polygon_movers"] and spec["attach"] == {"hours": 24, "skip_weekend": True}
    loose = markets.MarketLens({**yaml.safe_load((markets.LENS_DIR / "stocks.yaml").read_text(encoding="utf-8")),
                                "moves": {**spec, "extreme": {**spec["extreme"], "min_turnover": {"USD": 25000000}}}})
    assert loose.quote_band(upgrade(CABO)) == "extreme" and loose.quote_band(upgrade(ORBUS)) == "ordinary"   # no HKD floor given: not applied
    for board in ("crypto", "cn"):                                       # no `moves` section: nothing to apply
        lens = markets.MarketLens.load(board)
        assert not lens.move_sources and lens.move(event(up(WIMI), lens)) is None and lens.ceiling(event(up(WIMI), lens)) is None


def test_lone_means_nothing_in_the_event_says_why():
    wimi = up(WIMI, WIMI_BAR)
    assert LENS.move(event(wimi)) == ("extreme", True)                   # two quotes are still only quotes
    odds = notice("polymarket", "US:WIMI", "Will WIMI close above $3?", "", at(17, "21:30"), probability=0.4)
    assert LENS.move(event([*wimi, odds])) == ("extreme", True)          # nor are bettors' odds a reason
    # a filing, an announcement, a news item, a halt with a stated cause: not lone, no ceiling, today's scoring
    for other in (notice("sec_edgar", "US:WIMI", "WIMI 8-K: Item 8.01 Other Events", "其他披露", at(17, "21:30")),
                  notice("market_news", "US:WIMI", "WiMi announces hologram order", "", at(17, "13:00")),
                  halt("WIMI", "T12", at(17, "15:00"))):
        ev = event([*wimi, other])
        assert LENS.move(ev) == ("extreme", False) and LENS.move_stamp(ev) == "+" and LENS.move_cap(ev) is None
        assert LENS.score(ev, NOW) == BEFORE.score(event([*wimi, other], BEFORE), NOW)
    # a halt notice without a cause says nothing either; the ceiling is the higher of the two
    megl, gpus = event([MEGL_M1, *up(MEGL)]), event([GPUS_T3, *up(GPUS)])
    assert [LENS.move(e) for e in (megl, gpus)] == [("routine", True)] * 2 and LENS.halt_cap(megl) is None
    assert (LENS.move_cap(megl), LENS.move_cap(gpus)) == (20.0, 49.0)     # M1 + penny: 20; T3 (49 alone) + penny: still 49
    assert markets.cluster_market([AVRX_M1, *up(AVRX)], LENS)[0].canonical_key.endswith("20261214")   # two days: two events
    both = markets.build_event("mk:US:AVRX:20261214", [AVRX_M1, *up(AVRX)])   # … one card, as stored
    assert LENS.move(both) == ("ordinary", True) and LENS.move_cap(both) == 49.0 and LENS.halt_stamp(both) == "routine+"
    # an item of a price source without a change is not a quote (none exists in production; test fixtures do)
    bare = WIMI.model_copy(update={"metrics": {k: v for k, v in WIMI.metrics.items() if k != "change_pct"}})
    assert LENS.move(event([bare])) is None and LENS.ceiling(event([bare])) is None


def test_the_rule_score_of_a_quote_is_what_it_was_and_the_ceiling_comes_after_the_verdict():
    seen = at(19, "20:50")                                               # WIMI's card as its last run left it
    ev, old = event(up(WIMI, WIMI_BAR)), event([WIMI, WIMI_BAR], BEFORE)
    assert LENS.score(ev, seen) == BEFORE.score(old, seen)
    bd = LENS.score(ev, seen)
    assert bd.components == {"category": 18.0, "authority": 14.0, "freshness": 0.1, "confirm": 6.0, "heat": 15.0}
    markets.blend(bd, {"opportunity_score": 78, "one_liner_zh": "单日暴涨 474%"}, LENS)
    assert bd.total == 68.0                                              # 0.4 × 53.1 + 0.6 × 78 (70.5 in production, 6.2 fresher)
    markets.cap_halt(bd, ev, LENS)
    markets.cap_move(bd, ev, LENS)
    assert bd.total == 59.0 and bd.penalties == {"move_cap": -9.0} and markets.rule_score_of(bd) == 53.1
    assert bd.reasons[-1].startswith("异动封顶：只有行情") and "最高 59 分" in bd.reasons[-1]
    for item, verdict, cap in ((YIJING, 72, 20.0), (TAIJI, 45, 49.0), (NVDA, 95, 49.0)):
        ev = event(up(item))
        bd = LENS.score(ev, item.published_at + timedelta(hours=1))
        assert bd.total == BEFORE.score(event([item], BEFORE), item.published_at + timedelta(hours=1)).total >= 56
        markets.blend(bd, {"opportunity_score": verdict}, LENS)
        markets.cap_move(bd, ev, LENS)
        assert bd.total == cap and "move_cap" in bd.penalties
    low = event(up(MU))                                                  # under its ceiling: nothing is added
    bd = LENS.score(low, at(20, "14:45"))
    markets.blend(bd, {"opportunity_score": 55}, LENS)
    markets.cap_move(bd, low, LENS)
    assert bd.total == 49.0 or bd.penalties == {}
    with_filing = event([MU_8K, *up(MU.model_copy(update={"published_at": at(17, "21:30")}))])
    bd = LENS.score(with_filing, at(17, "22:00"))
    markets.blend(bd, {"opportunity_score": 95}, LENS)
    total = bd.total
    markets.cap_move(bd, with_filing, LENS)
    assert bd.total == total > 80 and bd.penalties == {} and bd.components["confirm"] == 6.0


def model(monkeypatch, score, category="股价异动"):
    """The judge, offline: `score(user prompt)` is its opportunity_score. Returns the calls it got."""
    calls = []

    def call(user, client=None, system=None, max_tokens=0, model=None):
        calls.append((user, system))
        return json.dumps({"headline_zh": "新标题", "one_liner_zh": "新结论", "opportunity_score": score(user), "category": category,
                           "what_happened_zh": "w", "why_matters_zh": "y", "watch_points_zh": ["a"], "affected_zh": "a",
                           "risk_zh": "原因不明", "claim_status": "行情数据"}, ensure_ascii=False)
    monkeypatch.setattr(llm, "_call", call)
    return calls


def no_model(monkeypatch):
    monkeypatch.setattr(llm, "_call", lambda *a, **k: pytest.fail("no model call"))


def test_the_judge_is_told_a_quote_alone_has_no_reason_and_reads_amounts_with_units(monkeypatch):
    calls = model(monkeypatch, lambda user: 30)
    system = markets.SYSTEMS["stocks"]
    assert "只有行情、原因不明的股价异动" in system and "一般 ≤40" in system and "≤15" in system and "不要换算" in system
    assert "严格合规：只陈述事实和可验证的后续节点，绝不给出买入、卖出、持有、目标价、仓位、涨跌预测等投资建议。\n" in system   # untouched
    assert "原因未披露的停牌" in system and "监管处罚、破产 ≥70" in system     # the halt paragraph and the scale: as they were
    for items, told in (([JINKE], True), ([WIMI, WIMI_BAR], True), ([MEGL_M1, MEGL], True), ([MU_8K, MU], False),
                        ([XUNCE_ANN], False)):
        ev = markets.build_event("mk:x", up(*items))
        ev.board = "stocks"
        out = markets.judge(ev, LENS.score(ev, NOW), LENS)
        user = calls[-1][0]
        assert out["opportunity_score"] == 30 and calls[-1][1].startswith(system)
        assert (markets.MOVE_NOTE in user) is told, items[0].title
        assert not any(n in user for n in markets.HALT_NOTES.values())   # a notice next to a quote is not a lone notice
    ev = event(up(JINKE))
    markets.judge(ev, LENS.score(ev, NOW), LENS)
    assert "成交额 455 万元" in calls[-1][0] and "成交额 455，" not in calls[-1][0]
    ev = event([XUNCE_ANN])
    markets.judge(ev, LENS.score(ev, NOW), LENS)
    assert calls[-1][0] == markets._prompt(ev, LENS.score(ev, NOW))      # an event without a quote: the prompt as it was


# ── C. the reaction joins its announcement ─────────────────────────────────────────────────────────────────────

def keys(items, context=()):
    return {e.canonical_key: [i.source for i in e.items] for e in markets.cluster_market(list(items), LENS, list(context))}


def test_gap_hours_do_not_count_the_weekend():
    assert markets.gap_hours(at(17, "21:02"), at(18, "15:25")) == pytest.approx(18.38, abs=0.01)
    fri, mon = at(18, "13:25"), at(21, "02:02")                          # 12-18 is a Friday
    assert markets.gap_hours(fri, mon) == pytest.approx(60.6, abs=0.1) and markets.gap_hours(fri, mon, True) == pytest.approx(12.6, abs=0.1)
    assert markets.gap_hours(at(20, "07:52"), mon, True) == pytest.approx(2.03, abs=0.01)   # announced on Sunday
    assert markets.gap_hours(at(19, "03:00"), at(19, "09:00"), True) == 0.0


def test_a_quote_joins_the_announcement_it_follows():
    """Micron: 8-K at 21:02 UTC on 12-17 (after the close), -8.01% on 12-18 at 15:25. Two UTC days, two cards."""
    assert keys([MU_8K, MU]) == {"mk:US:MU:20261217": ["sec_edgar", "price_moves"]}
    assert {e.canonical_key: len(e.items) for e in markets.cluster_market([MU_8K, MU], BEFORE)} == \
        {"mk:US:MU:20261217": 1, "mk:US:MU:20261218": 1}                 # before
    (ev,) = markets.cluster_market([MU_8K, *up(MU)], LENS)
    bd = LENS.score(ev, at(18, "16:00"))
    assert ev.id == markets.cluster_market([MU_8K], LENS)[0].id and ev.title == MU_8K.title and ev.first_seen == at(17, "21:02")
    assert (bd.components["confirm"], bd.components["heat"], bd.barrier_type) == (6.0, 8.0, "业绩财报") and LENS.move_cap(ev) is None
    # Friday evening's announcements, Monday morning's limit-down: 60.6 hours on the clock, 12.6 of trading days
    assert keys([*TIANPU_ANN, TIANPU]) == {"mk:CN:605255:20261218": ["cninfo", "cninfo", "price_moves"]}
    assert keys([XUNCE_ANN, XUNCE]) == {"mk:HK:03317:20261218": ["hkex_news", "price_moves"]}
    sunday = notice("cninfo", "CN:002368", "太极股份（002368）股票交易异常波动公告", "股价异动", at(20, "07:52", 41))
    assert keys([sunday, TAIJI]) == {"mk:CN:002368:20261220": ["cninfo", "price_moves"]}


def test_never_to_a_later_announcement_never_across_tickers_never_beyond_the_bound():
    later = notice("sec_edgar", "US:MU", "MU 8-K: Item 5.02", "高管变动", at(19, "01:00"))
    assert keys([MU, later]) == {"mk:US:MU:20261218": ["price_moves"], "mk:US:MU:20261219": ["sec_edgar"]}
    other = notice("sec_edgar", "US:MUX", "MUX 8-K: Item 2.02", "业绩财报", at(17, "21:02"))
    assert keys([other, MU]) == {"mk:US:MUX:20261217": ["sec_edgar"], "mk:US:MU:20261218": ["price_moves"]}
    # Methode: 8-K at 11:40 on 12-17, the quote of 12-18 15:25 is 27.8 hours later — the session after the next
    assert keys([MEI_8K, MEI]) == {"mk:US:MEI:20261217": ["sec_edgar"], "mk:US:MEI:20261218": ["price_moves"]}
    # 猫屎咖啡: a notice on 12-16 12:38, +10% on HK$24,670 on 12-18 05:10
    old = notice("hkex_news", "HK:01869", "KAFELAKU COFFEE（01869.HK）Change of Audit Committee Member", "高管变动", at(16, "12:38"))
    assert keys([old, KOPI]) == {"mk:HK:01869:20261216": ["hkex_news"], "mk:HK:01869:20261218": ["price_moves"]}
    # the latest item before the quote decides, in bound or not: nothing reaches behind it
    assert keys([MU_8K, notice("sec_edgar", "US:MU", "MU 8-K: Item 7.01", "其他披露", at(17, "23:30")), MU]) == \
        {"mk:US:MU:20261217": ["sec_edgar", "sec_edgar", "price_moves"]}
    # halt notices without a cause and bettors' odds are nothing to follow
    assert keys([halt("MU", "M1", at(17, "21:02")), MU]) == {"mk:US:MU:20261217": ["nasdaq_halts"], "mk:US:MU:20261218": ["price_moves"]}
    assert keys([halt("MU", "T12", at(17, "21:02")), MU]) == {"mk:US:MU:20261217": ["nasdaq_halts", "price_moves"]}
    odds = notice("polymarket", "US:MU", "Will Micron beat?", "", at(17, "21:02"), probability=0.6)
    assert keys([odds, MU]) == {"mk:US:MU:20261217": ["polymarket"], "mk:US:MU:20261218": ["price_moves"]}


def test_only_quotes_move_and_only_when_their_own_day_has_no_company_item():
    same_day = notice("sec_edgar", "US:MU", "MU 8-K: Item 8.01 Other Events", "其他披露", at(18, "21:30"))   # after the quote, same day
    assert keys([MU_8K, MU, same_day]) == {"mk:US:MU:20261217": ["sec_edgar"], "mk:US:MU:20261218": ["price_moves", "sec_edgar"]}
    m1 = halt("MU", "M1", at(18, "01:56"))                               # a notice is company on its day, as for halts
    assert keys([MU_8K, m1, MU]) == {"mk:US:MU:20261217": ["sec_edgar"], "mk:US:MU:20261218": ["nasdaq_halts", "price_moves"]}
    # filings never move: two days of filings are two events, as since bbf6968
    second = notice("sec_edgar", "US:MU", "MU 8-K: Item 5.02", "高管变动", at(18, "01:00"))
    assert keys([MU_8K, second]) == {"mk:US:MU:20261217": ["sec_edgar"], "mk:US:MU:20261218": ["sec_edgar"]}
    # every item is in exactly one event
    items = [MU_8K, MU, *TIANPU_ANN, TIANPU, MEI_8K, MEI, XUNCE_ANN, XUNCE, KOPI, JINKE]
    evs = markets.cluster_market(items, LENS)
    assert sorted(i.external_id for e in evs for i in e.items) == sorted(i.external_id for i in items)
    # other boards: no `attach`, nothing changes, context or not
    crypto = markets.MarketLens.load("crypto")
    coin = lambda eid, src, when: RawItem(source=src, layer="fact", external_id=eid, url=f"https://c.test/{eid}", title=eid,  # noqa: E731
                                           published_at=when, metrics={"entity": "COIN:LIT", "board": "crypto", "change_pct": 9.0})
    a, b = coin("news", "crypto_news", at(17, "21:02")), coin("trend", "coingecko_trending", at(18, "15:25"))
    assert [len(e.items) for e in markets.cluster_market([a, b], crypto)] == [1, 1]
    assert [e.canonical_key for e in markets.cluster_market([b], crypto, [a])] == ["mk:COIN:LIT:20261218"]


def test_the_scan_window_sliding_past_the_announcement_changes_nothing():
    """The 48h window drops an event's oldest item first. Keyed by day, the card then lost it: 「MEGL 因公司行动停牌」
    ended on one quote. `context` (run_boards: the items from before the window) keeps a card with a quote whole,
    and tells where a quote belongs."""
    whole = markets.cluster_market([MU_8K, MU], LENS)[0]
    slid = markets.cluster_market([MU], LENS, [MU_8K])                   # 21:02 on 12-19: the 8-K has left the window
    assert [(e.id, [i.source for i in e.items]) for e in slid] == [(whole.id, ["sec_edgar", "price_moves"])]
    assert keys([MU]) == {"mk:US:MU:20261218": ["price_moves"]}          # without the context the quote would re-key
    # a same-day card: halt notice at 01:56, quote at 15:11 — on 12-19 01:56 the notice leaves the window
    assert keys([MEGL], [MEGL_M1]) == keys([MEGL_M1, MEGL]) == {"mk:US:MEGL:20261217": ["nasdaq_halts", "price_moves"]}
    # … and the other way round: the quote came first and has left, the day's announcement is still in the window
    assert keys([ORBUS_ANN[1]], [ORBUS_ANN[0], ORBUS.model_copy(update={"published_at": at(17, "00:30")})]) == \
        {"mk:HK:06929:20261217": ["hkex_news", "price_moves", "hkex_news"]}
    # context makes no event of its own, and an event without a quote is the window's items, as before
    assert keys([XUNCE], [XUNCE_ANN, *TIANPU_ANN]) == {"mk:HK:03317:20261218": ["hkex_news", "price_moves"]}
    assert keys([TIANPU_ANN[1]], [TIANPU_ANN[0]]) == {"mk:CN:605255:20261218": ["cninfo"]}
    assert keys([MU_8K, MU], [MU_8K, MU]) == keys([MU_8K, MU])           # an item in both is counted once


def test_the_pair_bbf6968_left_to_the_story_merge_is_one_event_when_the_second_item_is_a_real_quote():
    """tests/test_board_stories.py::test_run_boards_hides_a_rebuilt_member_again_and_never_pushes_it builds an 8-K
    at 23:00 and a polygon_movers item two hours later, across midnight UTC, and expects two events for the story
    merge to join. Its polygon item carries no change_pct, so it is not a quote here and the test stands as it
    is. With the metrics the source really writes, clustering joins the pair and no judge is asked."""
    eightk = notice("sec_edgar", "US:JUNS", "JUNS 8-K: Item 1.01 Entry into a Material Definitive Agreement", "重大合同", at(19, "23:00"))
    as_in_that_test = RawItem(source="polygon_movers", layer="fact", external_id="2", url="https://hot.test/stocks/2",
                              title="JUNS 日线异动 +219.7%", published_at=at(20, "01:00"), metrics={"board": "stocks", "entity": "US:JUNS"})
    assert len(markets.cluster_market([eightk, as_in_that_test], LENS)) == 2
    real = bar("JUNS", 219.7, "收盘 4.1，成交额约 $80.0M", 20).model_copy(update={"published_at": at(20, "01:00")})
    assert keys([eightk, real]) == {"mk:US:JUNS:20261219": ["sec_edgar", "polygon_movers"]}


# ── D. the verdict follows the items ───────────────────────────────────────────────────────────────────────────

def test_a_verdict_is_stale_when_its_items_are_gone_not_only_when_the_count_changes():
    halt_only, both, quote_only = event([MEGL_M1]), markets.build_event("mk:US:MEGL:20261217", [MEGL_M1, *up(MEGL)]), event(up(MEGL))
    v = markets.stamp_verdict({"opportunity_score": 72, "category": "停复牌"}, halt_only, LENS)
    assert (v["_n_items"], v["_v"], v["_halt"], "_move" in v, len(v["_items"])) == (1, 2, "routine", False, 1)
    assert markets.verdict_fresh(v, halt_only, LENS)
    assert markets._fresh(v, len(quote_only.items), "stocks")            # one item, as when it was judged: passed
    assert not markets.verdict_fresh(v, quote_only, LENS)                # … but not the item it was written on
    grown = markets.stamp_verdict({"opportunity_score": 55, "category": "业绩财报"}, event([MU_8K]), LENS)
    assert markets.verdict_fresh(grown, markets.cluster_market([MU_8K, *up(MU)], LENS)[0], LENS)   # more items: tolerated as before
    assert not markets.verdict_fresh(grown, event(up(MU)), LENS)
    assert markets.item_ids([MU]) == markets.item_ids([markets._item_json(MU)]) == markets.item_ids(
        [MU.model_copy(update={"title": "美光科技（MU）股价异动 -9.50%"})])  # a quote's title changes through the day: same item
    assert markets.item_ids([MU]) != markets.item_ids([MU.model_copy(update={"published_at": at(19, "15:25", 20)})])   # tomorrow's
    # what a verdict's quote stands next to: a quote that gets its filing is judged again, and the other way round
    lone = markets.stamp_verdict({"opportunity_score": 30, "category": "股价异动"}, event(up(MU)), LENS)
    same_day = MU_8K.model_copy(update={"published_at": at(18, "21:02")})
    assert lone["_move"] == "lone" and markets.verdict_fresh(lone, event(up(MU)), LENS)
    assert not markets.verdict_fresh(lone, event([same_day, *up(MU)]), LENS) and both is not None
    # verdicts stored before 2026-12-21 carry no record: on an event that holds only a quote, one about a halt, a
    # filing or a deal is not the event's own; one about a price move stands, and so does any on a quote with company
    old = {"_v": 2, "_n_items": 1, "opportunity_score": 72, "category": "停复牌"}
    assert markets._fresh(old, 1, "stocks") and not markets.verdict_fresh(old, quote_only, LENS)
    assert not markets.verdict_fresh({**old, "category": "私有化退市"}, event(up(ORBUS)), LENS)
    assert markets.verdict_fresh({**old, "category": "股价异动"}, quote_only, LENS)
    assert markets.verdict_fresh({**old, "category": "业绩财报", "_n_items": 2}, markets.cluster_market([MU_8K, *up(MU)], LENS)[0], LENS)
    assert not markets.verdict_fresh({**old, "category": "股价异动", "_stale": "2026-12-21: …"}, quote_only, LENS)


def test_cn_and_crypto_verdicts_are_checked_as_before():
    """They share _fresh. On the copy no cn / crypto card showed a verdict about items it no longer held (crypto:
    22 shrunk cards, every headline about the coin's remaining items), so they record and check nothing new."""
    for board in ("crypto", "cn"):
        lens = markets.MarketLens.load(board)
        a = RawItem(source="crypto_news", layer="fact", external_id="a", url="https://c.test/a", title="Gala 跨链桥被黑",
                    published_at=at(20, "02:00"), metrics={"board": board})
        b = a.model_copy(update={"external_id": "b", "url": "https://c.test/b", "title": "另一条"})
        ev_a, ev_b = markets.build_event("k", [a]), markets.build_event("k", [b])
        v = markets.stamp_verdict({"opportunity_score": 60}, ev_a, lens)
        assert v == {"opportunity_score": 60, "_n_items": 1, "_v": markets.verdict_version(board)}
        assert markets.verdict_fresh(v, ev_b, lens) == markets._fresh(v, 1, board) is True
        assert markets.verdict_fresh({**v, "_items": ["x"]}, ev_b, lens)
    assert markets.ITEM_BOARDS == ("stocks",)


# ── runs ───────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_DB", str(tmp_path / "m.db"))
    monkeypatch.setenv("FS_STORY_MERGE", "0")
    store = Store(str(tmp_path / "m.db"))
    yield store, EventStore(store)
    store.close()


def run(store, es, items, now, use_llm=True):
    store.upsert_items(list(items))
    got = markets.run_boards(list(items), store, es, now, Config(), False, [], use_llm=use_llm)[1]
    return {e.canonical_key[3:]: (e, b) for e, b in got}


def test_runs_hold_a_lone_quote_down_and_judge_again_when_its_filing_arrives(db, monkeypatch):
    store, es = db
    calls = model(monkeypatch, lambda user: 80)                          # a judge that ignores the new prompt
    got = run(store, es, [XUNCE, JINKE], at(21, "02:14"))                # stored before the change: no units, no amount
    assert len(calls) == 1 and "迅策" in calls[0][0] and markets.MOVE_NOTE in calls[0][0] and "5.473 亿港元" in calls[0][0]
    ev, bd = got["HK:03317:20261221"]
    assert bd.total == 49.0 and bd.penalties == {"move_cap": -23.8}       # 0.4 × 61.9 + 0.6 × 80 = 72.8: held at 49
    v = es.get_llm(ev.id)
    assert (v["_move"], v["_n_items"], v["_items"]) == ("lone", 1, markets.item_ids([XUNCE]))
    assert es.get_event(ev.id)["items"][0]["metrics"]["amount"] == 547261593.0
    # 金科股份 at 0.46 元: never sent to the judge, 20 on the card, no 「待 LLM 研判」 it would never get
    _, bd = got["CN:000656:20261221"]
    assert bd.total == 20.0 and bd.penalties == {"move_cap": -36.7} and not any("待 LLM 研判" in r for r in bd.reasons)
    assert run(store, es, [XUNCE, JINKE], at(21, "03:14")) and len(calls) == 1            # cached
    # an announcement on the quote's own day: judged again on both, no ceiling
    news = notice("hkex_news", "HK:03317", "XUNCE（03317.HK）Inside Information：Strategic Cooperation", "内幕消息", at(21, "04:00"))
    got = run(store, es, [XUNCE, JINKE, news], at(21, "04:14"))
    assert len(calls) == 2 and markets.MOVE_NOTE not in calls[1][0]
    ev, bd = got["HK:03317:20261221"]
    assert bd.total > 60 and "move_cap" not in bd.penalties and es.get_llm(ev.id)["_move"] == "+"


def test_the_judges_budget_goes_to_what_can_reach_the_feed(db, monkeypatch):
    store, es = db
    monkeypatch.setenv("FS_LLM_TRIAGE_MARKETS", "1")
    calls = model(monkeypatch, lambda user: 50)
    results = notice("hkex_news", "HK:00343", "CULTURECOM（00343.HK）Final Results", "业绩财报", at(21, "01:00"))
    now = at(21, "02:14")
    assert (LENS.score(event(up(TAIJI)), now).total, LENS.score(event([results]), now).total) == (56.9, 52.6)   # by rule
    run(store, es, [TAIJI, results, JINKE], now)
    assert len(calls) == 1 and "CULTURECOM" in calls[0][0]               # before: the quote (56.9, held at 49) took the one call
    run(store, es, [TAIJI, results, JINKE], at(21, "03:14"))
    assert len(calls) == 2 and "太极股份" in calls[1][0]                   # then the quote; the routine one never
    run(store, es, [TAIJI, results, JINKE], at(21, "04:14"))
    assert len(calls) == 2


def test_runs_put_the_reaction_into_the_announcements_card(db, monkeypatch):
    store, es = db
    calls = model(monkeypatch, lambda user: 72, category="监管处罚")
    got = run(store, es, TIANPU_ANN, at(18, "14:14"))
    card, bd = got["CN:605255:20261218"]
    assert len(calls) == 1 and bd.total == round(0.4 * 62.7 + 0.6 * 72, 1) == 68.3
    # Monday, 02:14: the announcements are 60.8 hours old and out of the 48h window; the quote comes in
    store.upsert_items([TIANPU])
    got = markets.run_boards([TIANPU], store, es, at(21, "02:14"), Config(), False, [], use_llm=True)[1]
    assert [(e.id, [i.source for i in e.items]) for e, _ in got] == [(card.id, ["cninfo", "cninfo", "price_moves"])]
    bd = got[0][1]
    assert len(calls) == 1                                               # one more item: the verdict it has stands
    assert bd.components == {"category": 28.0, "authority": 20.0, "freshness": 14.9, "confirm": 6.0, "heat": 10.0, "llm": 72.0}
    assert bd.total == round(0.4 * 78.9 + 0.6 * 72, 1) == 74.8 and bd.penalties == {}
    cards = es.list_events(board="stocks")
    assert [c["id"] for c in cards] == [card.id] and len(cards[0]["items"]) == 3   # no card for the quote
    assert cards[0]["first_seen"].startswith("2026-12-18T13:25") and cards[0]["llm"]["headline_zh"] == "新标题"
    # two days on, the quote is the last of the three in the window: the card is still whole
    got = markets.run_boards([TIANPU], store, es, at(23, "01:14"), Config(), False, [], use_llm=True)[1]
    assert [len(e.items) for e, _ in got] == [3] and len(calls) == 1 and len(es.list_events(board="stocks")) == 1


def test_a_quotes_own_card_from_an_earlier_run_is_hidden_under_the_announcements(db, monkeypatch):
    """The cards in the window on the day of the deploy: a card for the announcement, a card for the quote."""
    store, es = db
    no_model(monkeypatch)
    old_a, old_b = save(store, es, [MU_8K], 78, at(18, "15:50")), save(store, es, [MU], 55, at(18, "15:50"), category="股价异动")
    assert len(es.list_events(board="stocks")) == 2
    got = run(store, es, [MU_8K, MU], at(18, "16:14"), use_llm=False)
    assert list(got) == ["US:MU:20261217"] and got["US:MU:20261217"][0].id == old_a
    assert [c["id"] for c in es.list_events(board="stocks")] == [old_a]
    hidden = es.get_event(old_b)                                         # nothing is deleted
    assert hidden["merged_into"] == old_a and hidden["llm"]["opportunity_score"] == 55 and len(hidden["items"]) == 1
    # a filing on the quote's own day: the quote goes back to its day, whose card is the hidden one, visible again
    late = notice("sec_edgar", "US:MU", "MU 8-K: Item 8.01 Other Events", "其他披露", at(18, "21:30"))
    got = run(store, es, [MU_8K, MU, late], at(18, "22:14"), use_llm=False)
    assert {k: [i.source for i in e.items] for k, (e, _) in got.items()} == \
        {"US:MU:20261217": ["sec_edgar"], "US:MU:20261218": ["price_moves", "sec_edgar"]}
    assert sorted(c["id"] for c in es.list_events(board="stocks")) == sorted([old_a, old_b])
    assert [len(es.get_event(i)["items"]) for i in (old_a, old_b)] == [1, 2]


def test_a_quote_that_left_an_announcement_out_of_the_window_is_taken_out_of_its_card(db, monkeypatch):
    store, es = db
    no_model(monkeypatch)
    friday = run(store, es, [XUNCE_ANN], at(18, "11:14"), use_llm=False)["HK:03317:20261218"][0]
    store.upsert_items([XUNCE])
    markets.run_boards([XUNCE], store, es, at(21, "02:14"), Config(), False, [], use_llm=False)
    assert [i["source"] for i in es.get_event(friday.id)["items"]] == ["hkex_news", "price_moves"]
    score_with = es.get_event(friday.id)["score"]
    # 04:00 on Monday: an announcement of its own day. The quote belongs there now; Friday's card is out of the window
    news = notice("hkex_news", "HK:03317", "XUNCE（03317.HK）Inside Information：Strategic Cooperation", "内幕消息", at(21, "04:00"))
    store.upsert_items([news])
    got = markets.run_boards([XUNCE, news], store, es, at(21, "04:14"), Config(), False, [], use_llm=False)[1]
    assert [(e.canonical_key, len(e.items)) for e, _ in got] == [("mk:HK:03317:20261221", 2)]
    fri = es.get_event(friday.id)
    assert [i["source"] for i in fri["items"]] == ["hkex_news"] and fri["merged_into"] is None
    assert fri["score"] < score_with and "confirm" not in fri["components"] and "heat" not in fri["components"]
    held = [markets.item_ids([i])[0] for c in es.list_events(board="stocks") for i in c["items"] if i["source"] == "price_moves"]
    assert held == markets.item_ids([XUNCE])                             # in exactly one card


# ── stored cards: `firstsignal rescore --board stocks [--no-judge]` ────────────────────────────────────────────

def save(store, es, items, verdict, seen, category=None, n=None, hold=None):
    """One card as production had it: built and scored by the code before this change at `seen` (its last run),
    blended with its verdict. `hold`: the items the card holds now, if the scan window has dropped the others."""
    store.upsert_items(list(items))
    held = list(hold) if hold is not None else list(items)
    ev = markets.build_event(markets.cluster_market(list(items), BEFORE)[0].canonical_key if hold is None else
                             f"mk:{held[0].metrics['entity']}:{held[0].published_at:%Y%m%d}", held)
    ev.board, ev.entities = "stocks", [held[0].metrics["entity"]]
    ev.title = sorted(held, key=markets._authority_first(BEFORE))[0].title
    bd = BEFORE.score(ev, seen)
    v = None
    if verdict is not None:
        v = {"opportunity_score": verdict, "headline_zh": "旧标题", "one_liner_zh": "旧结论", "category": category or bd.barrier_type,
             "_v": markets.verdict_version("stocks"), "_n_items": n or len(held)}
        markets.blend(bd, v, BEFORE)
    es.save_events([(ev, bd)], "stocks", seen)
    if v is not None:
        es.set_llm(ev.id, v)
    return ev.id


# name → (items in raw_items, items the card holds, verdict, its category, last run, stored score, after --no-judge)
CARDS = {
    # B. quotes alone
    "WIMI": ([WIMI, WIMI_BAR], None, 78, "股价异动", at(19, "20:50"), 68.0, 59.0),            # extreme
    "金科股份": ([JINKE], None, 45, "股价异动", NOW, 49.4, 20.0),                               # under 1 元: production's 49.4
    "太极股份": ([TAIJI], None, 45, "股价异动", NOW, 49.5, 49.0),                               # ordinary, production's 49.5
    "KOPI": ([KOPI], None, 18, "股价异动", at(20, "04:50"), 27.6, 20.0),                       # HK$24,670: production's 27.6
    "CABO": ([CABO], None, 30, "股价异动", at(20, "14:45"), 36.9, 36.9),                       # under its ceiling: as it was
    # C. the reaction and its announcement, two cards
    "MU 8-K": ([MU_8K], None, 78, "业绩财报", at(19, "20:50"), 62.0, 67.7),
    "MU": ([MU], None, 55, "股价异动", at(20, "14:45"), 49.1, 49.1),                           # production's 49.1; hidden after
    "MEI": ([MEI_8K, MEI], [MEI], 35, "股价异动", at(20, "14:45"), 37.6, 37.6),                # 27.8 hours after its 8-K: stays; production's 37.6
    # D. verdicts about items the card no longer holds (production's scores: 59.9 and 68.1)
    "MEGL": ([MEGL_M1, MEGL], [MEGL], 72, "停复牌", at(19, "14:50"), 59.9, 20.0),
    "06929": ([*ORBUS_ANN, ORBUS], [ORBUS], 82, "私有化退市", at(19, "1:15".zfill(5)), 68.1, 59.0),
    # E. a technical halt notice and a quote, verdict from the prompt that put any halt at 70+
    "DCX": ([DCX, DCX_M1], None, 62, "停复牌", at(19, "20:50"), None, 20.0),
    "AVRX": ([AVRX_M1, AVRX], None, 72, "停复牌", at(16, "14:00"), None, 49.0),
    # untouched: a quote with its filing on the same day, cards without a quote
    "KMX": ([notice("sec_edgar", "US:KMX", "KMX CARMAX INC 8-K: Item 2.02 Results of Operations and Financial Condition", "业绩财报",
                    at(17, "12:00", 32), form="8-K"), KMX], None, 72, "业绩财报", at(19, "14:50"), 66.4, 66.4),
    "XUNCE 公告": ([XUNCE_ANN], None, 35, "高管变动", at(20, "09:50"), 33.9, 33.9),             # production's 33.9; its quote is not in this feed
    "lone T1": ([halt("LONE", "T1", at(20, "20:00"))], None, None, None, NOW, None, None),
}


@pytest.fixture
def feed(db):
    store, es = db
    ids = {}
    for name, (items, hold, verdict, cat, seen, _, _) in CARDS.items():
        if name in ("DCX", "AVRX"):                                      # one card over two UTC days, as the window keyed them then
            store.upsert_items(items)
            ev = markets.build_event(f"mk:{items[0].metrics['entity']}:{min(i.published_at for i in items):%Y%m%d}", items)
            ev.board = "stocks"
            bd = BEFORE.score(ev, seen)
            v = {"opportunity_score": verdict, "headline_zh": "旧标题", "category": cat, "_v": 2, "_n_items": 2}
            markets.blend(bd, v, BEFORE)
            es.save_events([(ev, bd)], "stocks", seen)
            es.set_llm(ev.id, v)
            ids[name] = ev.id
        else:
            ids[name] = save(store, es, items, verdict, seen, category=cat, hold=hold)
    return store, es, ids


def rows(store):
    return {r["id"]: tuple(r) for r in store.conn.execute("SELECT id, score, breakdown_json, llm_json, items_json, merged_into FROM events")}


def scores(store, ids):
    got = dict(store.conn.execute("SELECT id, score FROM events"))
    return {name: got[i] for name, i in ids.items()}


def test_the_fixture_holds_the_cards_as_production_stored_them(feed):
    store, es, ids = feed
    assert {n: s for n, s in scores(store, ids).items() if CARDS[n][5] is not None} == {n: c[5] for n, c in CARDS.items() if c[5] is not None}
    assert [i["source"] for i in es.get_event(ids["MEGL"])["items"]] == ["price_moves"] and es.get_event(ids["MEGL"])["llm"]["category"] == "停复牌"
    assert max(scores(store, {n: ids[n] for n in ("WIMI", "MEGL", "06929", "DCX", "AVRX")}).values()) > 60
    assert len(es.list_events(board="stocks")) == len(CARDS)


def test_rescore_without_the_model_settles_stored_cards(feed, monkeypatch):
    store, es, ids = feed
    no_model(monkeypatch)
    was = rows(store)
    stats = markets.rejudge_stored(store, "stocks", now=NOW, use_llm=False)
    now = rows(store)
    after = scores(store, ids)
    assert {n: after[n] for n, c in CARDS.items() if c[6] is not None} == {n: c[6] for n, c in CARDS.items() if c[6] is not None}
    # MEGL, 06929 (verdicts about items they did not hold), DCX, AVRX (technical halt + quote, old prompt); the lone T1 is unjudged
    assert stats == {"due": 4, "done": 0, "failed": 0, "rule_updated": 9}
    card = {n: es.get_event(i) for n, i in ids.items()}
    # B: the ceiling is a penalty of its own, with its reason; the rule part and the verdict are as they were
    assert card["WIMI"]["penalties"] == {"move_cap": -9.0} and card["WIMI"]["components"]["llm"] == 78.0
    assert card["WIMI"]["reasons"][-1].startswith("异动封顶：只有行情，没有公告、新闻或说明原因的停牌：涨跌幅和成交额都很大")
    assert card["金科股份"]["penalties"] == {"move_cap": -29.4} and "例行波动" in card["金科股份"]["reasons"][-1]
    assert card["太极股份"]["penalties"] == {"move_cap": -0.5} and card["KOPI"]["penalties"] == {"move_cap": -7.6}
    assert now[ids["CABO"]] == was[ids["CABO"]] and now[ids["MEI"]] == was[ids["MEI"]]
    assert not any(c["score"] >= 60 for c in card.values() if all(i["source"] in LENS.move_sources for i in c["items"]))
    # C: Micron's quote is in the 8-K's card — same id, same verdict, confirmation and heat — and its own card is hidden
    mu = card["MU 8-K"]
    assert mu["id"] == ids["MU 8-K"] and [i["source"] for i in mu["items"]] == ["sec_edgar", "price_moves"]
    assert mu["components"] == {"category": 18.0, "authority": 20.0, "freshness": 0.2, "confirm": 6.0, "heat": 8.0, "llm": 78.0}
    assert mu["llm"] == json.loads(was[ids["MU 8-K"]][3]) and mu["penalties"] == {} and mu["updated_at"].startswith("2026-12-20T14:45")
    assert card["MU"]["merged_into"] == ids["MU 8-K"] and now[ids["MU"]][:5] == was[ids["MU"]][:5]
    assert [c["id"] for c in es.list_events(board="stocks") if "MU" in c["canonical_key"]] == [ids["MU 8-K"]]
    # D: the items of the card's day are back; the verdict is marked, out of the score, and due
    assert [i["source"] for i in card["MEGL"]["items"]] == ["nasdaq_halts", "price_moves"]
    assert card["MEGL"]["llm"]["_stale"] == "2026-12-21: about 停复牌, on an event that holds a quote and nothing that says why"
    assert "llm" not in card["MEGL"]["components"] and card["MEGL"]["llm"]["headline_zh"] == "旧标题"   # kept until judged
    orbus = card["06929"]
    assert [i["source"] for i in orbus["items"]] == ["hkex_news", "hkex_news", "price_moves"] and orbus["title"] == ORBUS_ANN[0].title
    assert orbus["penalties"] == {"unjudged": -8.2} and "_stale" in orbus["llm"] and orbus["first_seen"].startswith("2026-12-17T00:00")
    # E: 58.6 and 58.0 by rule alone (18 + 18 + 6, heat, freshness); held by the band of the quote, the notice adds nothing
    assert (card["DCX"]["penalties"], card["AVRX"]["penalties"]) == ({"move_cap": -38.6}, {"move_cap": -9.0})
    assert [markets.rule_score_of(markets.ScoreBreakdown(components=card[n]["components"], penalties=card[n]["penalties"]))
            for n in ("DCX", "AVRX")] == [58.6, 58.0]
    assert "_stale" in card["DCX"]["llm"] and "_stale" in card["AVRX"]["llm"]
    # nothing else: not one byte
    same = [ids[n] for n in ("KMX", "XUNCE 公告", "lone T1", "CABO", "MEI")]
    assert all(now[i] == was[i] for i in same)
    # settled: a second pass changes nothing
    assert markets.rejudge_stored(store, "stocks", now=NOW, use_llm=False) == {"due": 4, "done": 0, "failed": 0, "rule_updated": 0}
    assert rows(store) == now


def test_a_full_rescore_judges_the_stale_verdicts_again_and_the_ceilings_hold(feed, monkeypatch):
    store, es, ids = feed
    calls = model(monkeypatch, lambda user: 90 if "ORBUSNEICH" in user else 80)   # a judge that ignores the new prompt
    stats = markets.rejudge_stored(store, "stocks", now=NOW)
    assert stats == {"due": 4, "done": 4, "failed": 0, "rule_updated": 9} and len(calls) == 4
    told = {name: next(user for user, _ in calls if key in user) for name, key in
            (("MEGL", "MEGL"), ("06929", "ORBUSNEICH"), ("DCX", "DCX"), ("AVRX", "AVRX"))}
    assert all(markets.MOVE_NOTE in told[n] for n in ("MEGL", "DCX", "AVRX")) and markets.MOVE_NOTE not in told["06929"]
    assert "成交额 11.93 万美元" in told["MEGL"] and "成交额 5115 万港元" in told["06929"]   # the quote's own text, with its unit
    card = {n: es.get_event(i) for n, i in ids.items()}
    assert (card["MEGL"]["score"], card["DCX"]["score"], card["AVRX"]["score"]) == (20.0, 20.0, 49.0)
    assert card["06929"]["score"] == round(0.4 * 67.2 + 0.6 * 90, 1) == 80.9 and card["06929"]["penalties"] == {}   # its announcement is back
    for n in ("MEGL", "06929", "DCX", "AVRX"):
        v = card[n]["llm"]
        assert "_stale" not in v and v["headline_zh"] == "新标题" and len(v["_items"]) == len(card[n]["items"]) == v["_n_items"]
        assert v["_move"] == ("+" if n == "06929" else "lone") and "_rejudged" in v
    assert card["MEGL"]["llm"]["_halt"] == "routine+" and card["WIMI"]["score"] == 59.0
    now = rows(store)
    no_model(monkeypatch)                                                 # judged on what they hold now: nothing is due
    assert markets.rejudge_stored(store, "stocks", now=NOW) == {"due": 0, "done": 0, "failed": 0, "rule_updated": 0}
    assert rows(store) == now


def test_a_failed_call_leaves_the_card_on_its_ceiling_and_due(feed, monkeypatch):
    store, es, ids = feed
    monkeypatch.setattr(llm, "_call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert markets.rejudge_stored(store, "stocks", now=NOW) == {"due": 4, "done": 0, "failed": 4, "rule_updated": 9}
    assert es.get_event(ids["MEGL"])["score"] == 20.0 and "_stale" in es.get_event(ids["MEGL"])["llm"]
    assert markets.rejudge_stored(store, "stocks", now=NOW, use_llm=False)["due"] == 4


def test_cli_rescore_no_judge_reports_what_a_full_pass_would_ask(feed, monkeypatch):
    from typer.testing import CliRunner

    from firstsignal.cli import app
    store, es, ids = feed
    no_model(monkeypatch)
    for k in ("FS_LLM_BASE_URL", "FS_LLM_API_KEY", "FS_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    res = CliRunner().invoke(app, ["rescore", "--board", "stocks", "--no-judge", "--days", "100000"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout.strip().splitlines()[-1]) == {"due": 4, "done": 0, "failed": 0, "rule_updated": 9}
    assert es.get_event(ids["WIMI"])["score"] == 59.0 and es.get_event(ids["MU"])["merged_into"] == ids["MU 8-K"]


def test_the_card_labels_the_new_penalty():
    util = (markets.Path(markets.__file__).parent / "web" / "static" / "js" / "util.js").read_text(encoding="utf-8")
    assert 'move_cap: "异动封顶"' in util and 'halt_cap: "停牌封顶"' in util
