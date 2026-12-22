"""Stocks board (2026-12-21): a halt card ranks by what is known about WHY trading stopped, not by the stop.

Measured on production that morning (~02:20 UTC): 13 of the top 16 stocks cards were halts, 12 of them Nasdaq M1
(corporate action) notices stamped 20:56 ET on Sunday 12-20 — 停复牌 +22, nasdaq_halts +18, freshness +15 = rule 55,
verdict 72, stored 65.2, with nothing but a code. The halt cases below are those cards (tickers, codes, times
and metrics as stored; verdicts worked back from the stored totals, which come out to the decimal; only APVO's
issue name was recorded) and the halts that are worth a card. The other cards of the feed (FILLER) are made up: production's were not
recorded, so the feed shows the direction and the bands, not production's exact ranks.
"""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import yaml

from firstsignal import llm, markets
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem
from firstsignal.sources import REGISTRY
from firstsignal.sources.markets_us import HALT_REASON, ROUTINE_HALT_CODES, _us_eastern
from firstsignal.storage import Store

NOW = datetime(2026, 12, 21, 2, 20, tzinfo=timezone.utc)      # the run whose feed was measured
M1_AT = _us_eastern("12/20/2026", "20:56:00")                  # 01:56 UTC: the Sunday-evening batch
LENS = markets.MarketLens.load("stocks")
# the lens before this change: the same file without its `halts` section (nothing else in it changed)
BEFORE = markets.MarketLens({k: v for k, v in yaml.safe_load(
    (markets.LENS_DIR / "stocks.yaml").read_text(encoding="utf-8")).items() if k != "halts"})
# ticker → the verdict its card had (worked back from the stored totals: 65.2 / 59.2 / 55.0 / 49.0)
M1 = {"APVO": 72, "CDT": 62, "BMGL": 62, "OLB": 62, "VGAS": 62, "BOLD": 62, "TRNR": 62, "MTEK": 62,
      "PWCM": 55, "RETO": 55, "BTTC": 55, "SXTC": 55, "IZM": 55, "QNME": 45, "MTEKW": 45}
M1_STORED = {72: 65.2, 62: 59.2, 55: 55.0, 45: 49.0}
TOP = 16


def nasdaq(sym, code, name="", at=M1_AT, resumed=""):
    """A nasdaq_halts item as NasdaqHaltsSource builds it."""
    return RawItem(source="nasdaq_halts", layer="fact", external_id=f"{sym}:{at:%m/%d/%Y:%H:%M:%S}",
                   url=f"https://www.nasdaqtrader.com/Trader.aspx?id=TradeHalts#{sym}",
                   title=f"{sym} {name or sym + ' Inc'} 交易暂停：{HALT_REASON.get(code, code)}（{code}，NASDAQ）",
                   text=f"恢复交易：{resumed}" if resumed else "恢复时间未定", published_at=at,
                   metrics={"entity": f"US:{sym}", "ticker": sym, "market": "US", "halt_code": code,
                            "resumed": bool(resumed), "category_hint": "停复牌", "board": "stocks"})


def item(source, eid, title, entity, cat, at, **metrics):
    market, _, ticker = entity.partition(":")
    return RawItem(source=source, layer="fact", external_id=eid, url=f"https://m.test/{eid}", title=title, text=title,
                   published_at=at, metrics={"entity": entity, "ticker": ticker, "market": market,
                                             "category_hint": cat, "board": "stocks", **metrics})


def ago(hours):
    return NOW - timedelta(hours=hours)


def cninfo_halt(title="ST龙元（600491）关于筹划重大事项停牌的公告", at=ago(1.6)):
    return item("cninfo", f"cn-{title}", title, "CN:600491", "停复牌", at)


def hkex_halt(title="川控股（01420.HK）Trading Halt：Trading Halt", at=ago(1.6)):
    return item("hkex_news", f"hk-{title}", title, "HK:01420", "停复牌", at, hk_category="Trading Halt")


def filing(sym, items_text, cat, at=ago(1.0)):
    return item("sec_edgar", f"8k-{sym}", f"{sym} {sym} CORP 8-K: {items_text}", f"US:{sym}", cat, at, form="8-K")


# case → (the event's items, the verdict its card had or None). Real: the M1 batch, ST龙元, 川控股 (titles as the
# sources build them), the T12 code (TANH was halted on it earlier that week; made fresh here so that the feed
# shows whether it stays). Made up: ACME / LONE / RSPL, for the halt + filing and the news-pending cases.
CASES = {
    **{sym: ([nasdaq(sym, "M1", "Aptevo Therapeutics" if sym == "APVO" else "")], v) for sym, v in M1.items()},
    "TANH": ([nasdaq("TANH", "T12", "Tantech Holdings Ltd", at=ago(1.0))], 70),
    "ST龙元": ([cninfo_halt()], 72),
    "川控股": ([hkex_halt()], 62),
    "LONE": ([nasdaq("LONE", "T1", "Lone Corp", at=ago(1.0))], 68),
    "ACME": ([nasdaq("ACME", "T1", "Acme Corp", at=ago(1.5)), filing("ACME", "Item 8.01 Other Events", "其他披露")], 75),
    "RSPL": ([nasdaq("RSPL", "M1", "Resplit Inc", at=ago(1.5)),
              filing("RSPL", "Item 3.03 Material Modification to Rights of Security Holders", "股东权益变更")], 40),
}
# (rule score before, after) for an event last scored at NOW
RULE = {
    "APVO": (54.9, 32.9),     # 22 + 18 + 14.9 → the notice adds nothing: 0 + 18 + 14.9
    "TANH": (39.7, 54.7),     # the code states the cause: 22 + 18 + 14.7, without the -15 its 「补充」 cost it
    "ST龙元": (56.5, 56.5),    # the title states the cause: as before
    "川控股": (56.5, 42.5),    # 22 + 20 + 14.5 → 8 + 20 + 14.5: a halt, no cause, nothing else that day
    "LONE": (54.7, 40.7),     # 「待公布重大消息」 and nothing else: 8 + 18 + 14.7
    "ACME": (62.7, 62.7),     # the same notice with an 8-K that day: 22 + 20 + 14.7 + 6, as before
    "RSPL": (62.7, 46.7),     # a technical halt next to the 8-K: scored as the filing (6 + 20 + 14.7 + 6)
}
# made-up non-halt cards: (source, category, hours ago, verdict or None, extra metrics)
FILLER = [
    ("sec_edgar", "破产重整", 0.5, 78, {}), ("cninfo", "并购重组", 1.0, 72, {}), ("hkex_news", "内幕消息", 2.0, 70, {}),
    ("sec_edgar", "业绩财报", 0.6, 52, {}), ("cninfo", "业绩预告", 1.5, 50, {}), ("hkex_news", "业绩财报", 1.2, 48, {}),
    ("price_moves", "股价异动", 0.3, 46, {"heat": 10.0}), ("cninfo", "重大合同", 2.5, 45, {}),
    ("sec_edgar", "高管变动", 0.8, 44, {}), ("hkex_news", "增发配售", 1.8, 42, {}), ("cninfo", "减持", 0.7, 40, {}),
    ("price_moves", "股价异动", 1.1, None, {"heat": 10.0}), ("telegram", "", 0.4, None, {}),
    ("sec_edgar", "重大合同", 3.0, 38, {}), ("cninfo", "增持回购", 0.9, None, {}),
]


def event(items, lens=LENS):
    (ev,) = markets.cluster_market(list(items), lens)
    return ev


def filler_items(i):
    source, cat, hours, _, more = FILLER[i]
    return [item(source, f"f{i}", f"FILL{i:02d} 公告 {cat or 'wire headline'}", f"US:FILL{i:02d}", cat, ago(hours), **more)]


def save(store, es, items, verdict, seen=NOW):
    """One event as a run before this change left it: the old lens's rule score at `seen`, blended with its verdict."""
    store.upsert_items(items)
    ev = event(items, BEFORE)
    bd = BEFORE.score(ev, seen)
    if verdict is not None:
        markets.blend(bd, {"opportunity_score": verdict, "one_liner_zh": "旧结论"}, BEFORE)
    es.save_events([(ev, bd)], "stocks", seen)
    if verdict is not None:
        es.set_llm(ev.id, {"opportunity_score": verdict, "headline_zh": "旧标题", "one_liner_zh": "旧结论",
                           "_v": markets.verdict_version("stocks"), "_n_items": len(items)})
    return ev.id


@pytest.fixture
def feed(tmp_path, monkeypatch):
    """The stocks board of 2026-12-21 02:20 UTC: the halt cases and the filler, as stored before this change."""
    monkeypatch.setenv("FS_DB", str(tmp_path / "s.db"))
    store = Store(str(tmp_path / "s.db"))
    es = EventStore(store)
    ids = {name: save(store, es, items, verdict) for name, (items, verdict) in CASES.items()}
    ids |= {f"f{i}": save(store, es, filler_items(i), FILLER[i][3]) for i in range(len(FILLER))}
    # the batch of 12-17 20:56 ET, long resumed, last scored just before it left the 48h window
    old_at = _us_eastern("12/17/2026", "20:56:00")
    ids["ZNB"] = save(store, es, [nasdaq("ZNB", "M1", at=old_at, resumed="12/18/2026 09:30:00")], 62,
                      seen=old_at + timedelta(hours=47.4))
    ids["never"] = save(store, es, [nasdaq("NEVR", "M1")], None)          # a notice no run had the budget to judge
    yield store, es, ids
    store.close()


def is_halt(ev):
    return any((i.get("metrics") or {}).get("category_hint") == "停复牌" for i in ev["items"])


def top(es, n=TOP):
    return es.list_events(board="stocks", sort="hot", limit=n, now=NOW)


def rows(store):
    return {r["id"]: tuple(r) for r in store.conn.execute("SELECT id, score, breakdown_json, llm_json FROM events")}


def model(monkeypatch, score):
    """The judge, offline: `score(user prompt)` is its opportunity_score. Returns the calls it got."""
    calls = []

    def call(user, client=None, system=None, max_tokens=0, model=None):
        calls.append((user, system))
        return json.dumps({"headline_zh": "新标题", "one_liner_zh": "新结论", "opportunity_score": score(user),
                           "category": "停复牌", "what_happened_zh": "w", "why_matters_zh": "y",
                           "watch_points_zh": ["a"], "affected_zh": "a", "risk_zh": "原因尚未披露",
                           "claim_status": "官方公告"}, ensure_ascii=False)
    monkeypatch.setattr(llm, "_call", call)
    return calls


def no_model(monkeypatch):
    monkeypatch.setattr(llm, "_call", lambda *a, **k: pytest.fail("no model call"))


# ── the source ──────────────────────────────────────────────────────────────────────────────────────────────

def halts_rss(*entries):
    items = "".join(
        f"<item><title>{sym}</title><ndaq:HaltDate>12/20/2026</ndaq:HaltDate><ndaq:HaltTime>20:56:00</ndaq:HaltTime>"
        f"<ndaq:IssueSymbol>{sym}</ndaq:IssueSymbol><ndaq:IssueName>{name}</ndaq:IssueName>"
        f"<ndaq:Market>NASDAQ</ndaq:Market><ndaq:ReasonCode>{code}</ndaq:ReasonCode>"
        f"<ndaq:PauseThresholdPrice/><ndaq:ResumptionDate/><ndaq:ResumptionQuoteTime/><ndaq:ResumptionTradeTime/></item>"
        for sym, name, code in entries)
    return ('<?xml version="1.0" encoding="utf-8"?><rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/">'
            f"<channel><title>NASDAQTrader.com</title>{items}</channel></rss>")


def fetch_halts(params, *entries):
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=halts_rss(*entries))))
    return REGISTRY["nasdaq_halts"](params, client=client).fetch(datetime(2026, 12, 19, tzinfo=timezone.utc))


FEED = [("APVO", "Aptevo Therapeutics", "M1"), ("CDT", "CDT Equity", "M1"), ("NOQT", "No Quote", "M2"),
        ("LULD", "Limit Up", "LUDP"), ("STRD", "Straddle", "LUDS"), ("NYSE", "Listed Elsewhere", "M"),
        ("PAUS", "Paused", "T5"), ("QONL", "Quote Only", "T7"), ("LOWR", "Lower Case", "m1"),
        ("TANH", "Tantech Holdings Ltd", "T12"), ("NEWS", "News Pending", "T1"), ("SUSP", "Suspended", "H10"),
        ("MKTW", "Market Wide", "MWC1"), ("GONE", "Deleted", "D")]


def test_nasdaq_m1_m2_and_volatility_pauses_make_no_card_by_default():
    got = fetch_halts({}, *FEED)
    assert [i.metrics["halt_code"] for i in got] == ["T12", "T1", "H10", "MWC1", "D"]   # "M" is a code, not a prefix
    tanh = got[0]
    assert tanh.title == "TANH Tantech Holdings Ltd 交易暂停：交易所要求补充信息（T12，NASDAQ）"
    assert tanh.text == "恢复时间未定" and tanh.published_at == M1_AT == datetime(2026, 12, 21, 1, 56, tzinfo=timezone.utc)
    assert tanh.metrics == {"entity": "US:TANH", "ticker": "TANH", "market": "US", "halt_code": "T12", "resumed": False,
                            "category_hint": "停复牌"}
    # before: ["LUDP", "LUDS", "M"], tested with `code in skip_codes` — "M" never matched M1 / M2
    assert not {"M1", "M2"} & {i.metrics["halt_code"] for i in got}
    assert set(ROUTINE_HALT_CODES) == {"LUDP", "LUDS", "M", "M1", "M2", "T5", "T7"} <= set(HALT_REASON)


def test_the_skip_list_is_configurable_and_replaces_the_default():
    codes = lambda params: [i.metrics["halt_code"] for i in fetch_halts(params, *FEED)]  # noqa: E731
    assert codes({"skip_codes": []}) == [c.upper() for _, _, c in FEED]                   # everything, M1 included
    assert codes({"skip_codes": ["t1", " M1 "]}) == [c.upper() for _, _, c in FEED if c.upper() not in ("T1", "M1")]
    # the lens scores as routine exactly what the source skips: M1 items stored before the skip, or let through
    assert LENS.halt_codes["routine"] == set(ROUTINE_HALT_CODES)
    apvo = fetch_halts({"skip_codes": []}, *FEED)[0]
    assert apvo.title == "APVO Aptevo Therapeutics 交易暂停：公司行动（M1，NASDAQ）" and apvo.text == "恢复时间未定"
    mine = CASES["APVO"][0][0]                                           # the fixture's items are the source's
    assert (apvo.title, apvo.text, apvo.url, apvo.published_at) == (mine.title, mine.text, mine.url, mine.published_at)
    assert apvo.metrics | {"board": "stocks"} == mine.metrics


# ── what a notice says ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("code, tier", [
    *[(c, "stated") for c in ("T12", "H4", "H9", "H10", "H11", "T6", "D")],
    *[(c, "routine") for c in ("M1", "M2", "LUDP", "LUDS", "M", "T5", "T7", "m1")],
    *[(c, "undisclosed") for c in ("T1", "T2", "T3", "IPO1", "O1", "T8", "MWC1", "R4", "C3", "")],
])
def test_nasdaq_codes(code, tier):
    assert LENS.halt(event([nasdaq("XXXX", code)])) == (tier, True)


@pytest.mark.parametrize("notice, tier", [
    (cninfo_halt(), "stated"),
    (cninfo_halt("某公司（600001）关于筹划重大资产重组停牌的公告"), "stated"),
    (cninfo_halt("某公司（600001）关于股票交易异常波动停牌核查的公告"), "stated"),
    (cninfo_halt("某公司（600001）关于公司股票停牌的公告"), "undisclosed"),
    (cninfo_halt("某公司（600001）关于公司股票复牌的公告"), "undisclosed"),
    (hkex_halt(), "undisclosed"),
    (hkex_halt("某公司（00001.HK）Suspension：Suspension Of Trading"), "undisclosed"),
    (hkex_halt("某公司（00001.HK）Resumption：Resumption Of Trading"), "undisclosed"),
    (hkex_halt("某公司（00001.HK）Trading Halt：Trading Halt Pending Release Of Inside Information"), "stated"),
    (hkex_halt("某公司（00001.HK）Suspension：Suspension Of Trading - Delay In Publication Of Annual Results"), "stated"),
])
def test_notices_without_a_code_state_a_cause_in_the_title_or_not(notice, tier):
    assert LENS.halt(event([notice])) == (tier, True)


def test_alone_means_no_filing_announcement_or_price_move_that_day():
    t1 = nasdaq("ACME", "T1", at=ago(1.5))
    assert LENS.halt(event([t1])) == ("undisclosed", True) and LENS.halt_stamp(event([t1])) == "undisclosed"
    for other in (filing("ACME", "Item 8.01 Other Events", "其他披露"),
                  item("price_moves", "pm", "ACME 盘中 -31%", "US:ACME", "股价异动", ago(1.0), heat=15.0),
                  item("market_news", "mn", "Acme halted pending merger news", "US:ACME", "", ago(1.0))):
        ev = event([t1, other])
        assert LENS.halt(ev) == ("undisclosed", False) and LENS.halt_stamp(ev) == "undisclosed+" and LENS.halt_cap(ev) is None
    # a second notice or bettors' odds are not company; the best notice of the cluster decides the tier
    odds = item("polymarket", "pm1", "Will Acme be acquired?", "US:ACME", "", ago(1.0), probability=0.4)
    assert LENS.halt(event([t1, odds])) == ("undisclosed", True)
    assert LENS.halt(event([t1, nasdaq("ACME", "M1", at=ago(1.2))])) == ("undisclosed", True)
    assert LENS.halt(event([t1, nasdaq("ACME", "T12", at=ago(1.2))])) == ("stated", True)
    assert LENS.halt(event(filler_items(0))) is None and LENS.halt_stamp(event(filler_items(0))) is None
    assert (LENS.halt_cap(event([t1])), LENS.halt_cap(event([nasdaq("APVO", "M1")])), LENS.halt_cap(event([cninfo_halt()]))) \
        == (49.0, 20.0, None)


# ── the rule score ─────────────────────────────────────────────────────────────────────────────────────────────

def table():
    """case → (what its halt notice says, rule score before, rule score after), scored at NOW."""
    return {name: (LENS.halt_stamp(event(items)), BEFORE.score(event(items, BEFORE), NOW).total,
                   LENS.score(event(items), NOW).total) for name, (items, _) in CASES.items()}


def test_rule_scores_before_and_after_on_the_real_cases():
    t = table()
    assert {name: t[name][1:] for name in RULE} == RULE
    assert all(t[sym] == ("routine", *RULE["APVO"]) for sym in M1)
    assert {name: t[name][0] for name in RULE} == {"APVO": "routine", "TANH": "stated", "ST龙元": "stated", "川控股": "undisclosed",
                                                   "LONE": "undisclosed", "ACME": "undisclosed+", "RSPL": "routine+"}
    cause, lone, technical = RULE["ST龙元"][1], RULE["川控股"][1], RULE["APVO"][1]
    assert cause - lone == 14 and lone - technical >= 9                 # three bands, not one
    assert min(RULE[n][1] for n in ("TANH", "ST龙元", "ACME")) - max(RULE[n][1] for n in ("川控股", "LONE")) >= 12
    assert LENS.score(event(CASES["APVO"][0]), NOW).reasons[0] == "事件类型：停复牌（+0）"
    assert LENS.score(event(CASES["APVO"][0]), NOW).reasons[1] == markets.HALT_REASONS["routine"]
    assert markets.HALT_REASONS["undisclosed"] in LENS.score(event(CASES["川控股"][0]), NOW).reasons
    assert not set(markets.HALT_REASONS.values()) & set(LENS.score(event(CASES["ACME"][0]), NOW).reasons)
    # a halt with an important filing that day still scores as high as it did
    big = [nasdaq("ACME", "T1", at=ago(1.5)), filing("ACME", "Item 1.03 Bankruptcy or Receivership", "破产重整")]
    assert LENS.score(event(big), NOW).total == BEFORE.score(event(big, BEFORE), NOW).total == 72.7
    big[0] = nasdaq("ACME", "M1", at=ago(1.5))
    assert LENS.score(event(big), NOW).total == 72.7 and LENS.score(event(big), NOW).barrier_type == "破产重整"


def test_nothing_that_is_not_a_halt_scores_differently():
    for i in range(len(FILLER)):
        ev = event(filler_items(i))
        for at in (NOW, NOW + timedelta(hours=30)):
            assert LENS.score(ev, at) == BEFORE.score(event(filler_items(i), BEFORE), at)
        assert LENS.category(ev) == BEFORE.category(ev) and LENS.halt(ev) is None
        bd = LENS.score(ev, NOW)
        markets.cap_halt(bd, ev, LENS)
        assert bd == LENS.score(ev, NOW)
    for board in ("crypto", "cn"):                                       # no `halts` section: nothing to apply
        lens = markets.MarketLens.load(board)
        assert lens.halt_category == "" and lens.halt(event(CASES["APVO"][0], lens)) is None


# ── the judge ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_judge_is_told_a_lone_notice_has_no_cause(monkeypatch):
    calls = model(monkeypatch, lambda user: 30)
    system = markets.SYSTEMS["stocks"]
    assert "停牌待公布重大消息、破产" not in system and "监管处罚、破产 ≥70" in system       # no longer a ≥70 example
    assert "原因未披露的停牌" in system and "≤40" in system and "M1/M2" in system and "≤15" in system
    assert "绝不给出买入、卖出、持有、目标价、仓位、涨跌预测等投资建议" in system              # untouched
    for name, note in (("川控股", "undisclosed"), ("LONE", "undisclosed"), ("APVO", "routine"), ("ST龙元", None),
                       ("TANH", None), ("ACME", None), ("RSPL", None)):
        ev = event(CASES[name][0])
        out = markets.judge(ev, LENS.score(ev, NOW), LENS)
        user = calls[-1][0]
        assert out["opportunity_score"] == 30 and calls[-1][1].startswith(system)
        assert [n for n in markets.HALT_NOTES if markets.HALT_NOTES[n] in user] == ([note] if note else []), name
    ev = event(filler_items(0))
    markets.judge(ev, LENS.score(ev, NOW), LENS)
    assert calls[-1][0] == markets._prompt(ev, LENS.score(ev, NOW))      # every other event: the prompt as it was


# ── stored cards: `firstsignal rescore --board stocks [--no-judge]` ────────────────────────────────────────────

# case → (stored score before, after `rescore --board stocks --no-judge`)
STORED = {**{sym: (M1_STORED[v], 20.0) for sym, v in M1.items()}, "ZNB": (53.3, 20.0), "never": (54.9, 20.0),
          "TANH": (57.9, 57.9), "ST龙元": (65.8, 65.8), "ACME": (70.1, 70.1),
          "川控股": (59.8, 42.5), "LONE": (62.7, 40.7), "RSPL": (49.1, 42.7)}


def stored(store, ids):
    scores = dict(store.conn.execute("SELECT id, score FROM events"))
    return {name: scores[ids[name]] for name in STORED}


def test_the_fixture_holds_the_cards_that_were_measured(feed):
    store, es, ids = feed
    # the production totals to the decimal: 65.2 / 59.2 / 55.0 / 49.0 for the M1 batch, 65.8 ST龙元, 59.8 川控股
    assert stored(store, ids) == {name: before for name, (before, _) in STORED.items()}
    # 13 of the top 16 are halts, the count production had (8 of them M1 here, 12 there: this feed also holds the
    # halts worth a card, fresh)
    assert sum(map(is_halt, top(es))) == 13 and len(top(es)) == TOP


def test_stored_halts_fall_out_of_the_top_after_a_rescore_without_the_model(feed, monkeypatch):
    store, es, ids = feed
    no_model(monkeypatch)
    before, was = top(es), rows(store)
    name = {v: k for k, v in ids.items()}
    technical = [ids[s] for s in (*M1, "ZNB", "never")]

    stats = markets.rejudge_stored(store, "stocks", now=NOW, use_llm=False)
    # 17 M1 notices, RSPL (its halt no longer counts), 川控股 and LONE; the last two are what a full run would judge
    assert stats == {"due": 2, "done": 0, "failed": 0, "rule_updated": 20}
    after, now = top(es), rows(store)

    halts = lambda evs: sorted(name[e["id"]] for e in evs if is_halt(e))  # noqa: E731
    assert len(halts(before)) == 13 and sum(n in M1 for n in halts(before)) == 8
    assert halts(after) == ["ACME", "ST龙元", "TANH"]                     # 13 → 3 of the top 16, no M1 among them
    assert [name[e["id"]] for e in after][:6] == ["f0", "ACME", "f1", "ST龙元", "f2", "TANH"]
    assert stored(store, ids) == {n: after_ for n, (_, after_) in STORED.items()}
    assert all(now[i][1] == 20.0 for i in technical)                     # whatever the verdict was (72 … 45, none)
    # the lone notices without a cause are not gone: next below the 16th card, above every technical halt
    rest = [name[e["id"]] for e in es.list_events(board="stocks", sort="hot", limit=99, now=NOW)]
    assert rest[TOP:TOP + 4] == ["RSPL", "川控股", "f13", "LONE"] and all(rest.index(s) > rest.index("LONE") for s in M1)
    assert max(e["display_score"] for e in es.list_events(board="stocks", sort="hot", limit=99, now=NOW)
               if e["id"] in technical) < min(e["display_score"] for e in after)
    # halts with a cause, and everything that is not a halt: not one byte
    touched = {*technical, ids["川控股"], ids["LONE"], ids["RSPL"]}
    assert {k: v for k, v in now.items() if k not in touched} == {k: v for k, v in was.items() if k not in touched}
    assert {"TANH", "ST龙元", "ACME"} | {f"f{i}" for i in range(len(FILLER))} <= {name[k] for k in now if k not in touched}
    # no verdict is thrown away; a lone notice without a cause waits for the judge on its rule score
    assert all(now[k][3] == was[k][3] for k in now)
    assert (now[ids["川控股"]][1], now[ids["LONE"]][1], now[ids["RSPL"]][1]) == (42.5, 40.7, 42.7)
    apvo = es.get_event(ids["APVO"])
    assert apvo["components"] == {"category": 0.0, "authority": 18.0, "freshness": 14.9, "llm": 72.0}
    assert apvo["penalties"] == {"halt_cap": -36.4} and apvo["reasons"][-1].startswith("停牌封顶：")   # 0.4 × 32.9 + 0.6 × 72 = 56.4
    assert markets.rule_score_of(markets.ScoreBreakdown(**{k: apvo[k] for k in ("components", "penalties")})) == 32.9
    znb = es.get_event(ids["ZNB"])
    assert (was[ids["ZNB"]][1], znb["score"], znb["components"]["freshness"]) == (53.3, 20.0, 0.2)
    assert "llm" not in es.get_event(ids["川控股"])["components"] and es.get_event(ids["川控股"])["llm"]["opportunity_score"] == 62

    assert markets.rejudge_stored(store, "stocks", now=NOW, use_llm=False) == {"due": 2, "done": 0, "failed": 0, "rule_updated": 0}
    assert rows(store) == now                                             # settled: a second pass changes nothing


def test_a_full_rescore_asks_the_model_only_about_lone_notices_without_a_cause(feed, monkeypatch):
    store, es, ids = feed
    was = rows(store)
    # one judge that follows the new prompt, one that still says 「可能有大事」
    calls = model(monkeypatch, lambda user: 35 if "01420" in user else 80)
    stats = markets.rejudge_stored(store, "stocks", now=NOW)
    assert stats == {"due": 2, "done": 2, "failed": 0, "rule_updated": 20} and len(calls) == 2
    assert all(markets.HALT_NOTES["undisclosed"] in user for user, _ in calls)
    hk, lone = es.get_event(ids["川控股"]), es.get_event(ids["LONE"])
    assert hk["score"] == 38.0 and hk["penalties"] == {}                  # 0.4 × 42.5 + 0.6 × 35
    assert lone["score"] == 49.0 and lone["penalties"] == {"halt_cap": -15.3}   # 0.4 × 40.7 + 0.6 × 80 = 64.3: held at 49
    for ev, score_before in ((hk, 59.8), (lone, 62.7)):
        v = ev["llm"]
        assert (v["_halt"], v["_v"], v["_score_before"], v["headline_zh"]) == ("undisclosed", markets.verdict_version("stocks"), score_before, "新标题")
        assert sum(r.startswith("LLM 研判") for r in ev["reasons"]) == 1
    assert all(rows(store)[ids[s]][1] == 20.0 for s in (*M1, "ZNB", "never"))
    same = [ids[n] for n in ("TANH", "ST龙元", "ACME", *(f"f{i}" for i in range(len(FILLER))))]
    assert all(rows(store)[i] == was[i] for i in same)
    name = {v: k for k, v in ids.items()}
    assert sorted(name[e["id"]] for e in top(es) if is_halt(e)) == ["ACME", "LONE", "ST龙元", "TANH"]   # LONE at its ceiling

    now = rows(store)
    no_model(monkeypatch)                                                 # judged on what it says now: nothing is due
    assert markets.rejudge_stored(store, "stocks", now=NOW) == {"due": 0, "done": 0, "failed": 0, "rule_updated": 0}
    assert rows(store) == now


def test_a_failed_call_leaves_the_lone_notice_on_its_rule_score(feed, monkeypatch):
    store, es, ids = feed
    monkeypatch.setattr(llm, "_call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert markets.rejudge_stored(store, "stocks", now=NOW) == {"due": 2, "done": 0, "failed": 2, "rule_updated": 20}
    assert es.get_event(ids["川控股"])["score"] == 42.5 and es.get_event(ids["APVO"])["score"] == 20.0
    assert "_halt" not in es.get_event(ids["川控股"])["llm"]              # still due next time


def test_a_stored_t12_card_keeps_its_score_until_a_run_or_the_judge_sees_it(tmp_path, monkeypatch):
    """The -15 that 「补充」 cost a T12 notice is gone from the lens; a judged card outside the scan window keeps the
    score it has (as every halt with a cause), one nobody judged is judged like any event the lens moved."""
    store = Store(str(tmp_path / "t.db"))
    es = EventStore(store)
    judged = save(store, es, *CASES["TANH"])
    unjudged = save(store, es, [nasdaq("NCTY", "T12", at=ago(1.0))], None)
    assert es.get_event(judged)["penalties"] == es.get_event(unjudged)["penalties"] == {"routine": -15.0}
    calls = model(monkeypatch, lambda user: 70)
    assert markets.rejudge_stored(store, "stocks", now=NOW, use_llm=False) == {"due": 1, "done": 0, "failed": 0, "rule_updated": 0}
    assert markets.rejudge_stored(store, "stocks", now=NOW) == {"due": 1, "done": 1, "failed": 0, "rule_updated": 0}
    assert len(calls) == 1 and "NCTY" in calls[0][0] and not any(n in calls[0][0] for n in markets.HALT_NOTES.values())
    assert es.get_event(judged)["score"] == 57.9                          # 0.4 × 39.7 + 0.6 × 70, as stored
    ev = es.get_event(unjudged)
    assert ev["score"] == 63.9 and ev["penalties"] == {} and ev["llm"]["_halt"] == "stated"   # 0.4 × 54.7 + 0.6 × 70
    store.close()


def test_cli_rescore_no_judge_for_stocks(feed, monkeypatch):
    from typer.testing import CliRunner

    from firstsignal.cli import app
    store, es, ids = feed
    no_model(monkeypatch)
    for k in ("FS_LLM_BASE_URL", "FS_LLM_API_KEY", "FS_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    # fixture events are first seen in 2026-12; the command counts days back from the real clock
    res = CliRunner().invoke(app, ["rescore", "--board", "stocks", "--no-judge", "--days", "100000"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout.strip().splitlines()[-1]) == {"due": 2, "done": 0, "failed": 0, "rule_updated": 20}
    assert es.get_event(ids["APVO"])["score"] == 20.0 and es.get_event(ids["ST龙元"])["score"] == 65.8
    assert CliRunner().invoke(app, ["rescore", "--board", "crypto", "--no-judge"]).exit_code == 2   # as before


# ── runs ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_runs_hold_lone_notices_down_and_judge_again_when_a_filing_arrives(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_STORY_MERGE", "0")
    store = Store(str(tmp_path / "r.db"))
    es = EventStore(store)
    t1, m1 = nasdaq("ACME", "T1", at=ago(1.5)), nasdaq("APVO", "M1", "Aptevo Therapeutics")
    # an M1 item stored before the skip is still in the 48h window, with the verdict (72) the old prompt gave it
    save(store, es, [m1], 72)
    calls = model(monkeypatch, lambda user: 80)                           # a judge that ignores the new prompt
    run = lambda items: {e.entities[0]: (e, b) for e, b in markets.run_boards(  # noqa: E731
        items, store, es, NOW, Config(), False, [], use_llm=True)[1]}

    got = run([t1, m1])
    assert len(calls) == 1 and markets.HALT_NOTES["undisclosed"] in calls[0][0]   # the M1 card costs no call
    assert got["US:APVO"][1].total == 20.0 and got["US:APVO"][1].penalties == {"halt_cap": -36.4}
    assert got["US:ACME"][1].total == 49.0                                # 0.4 × 40.5 + 0.6 × 80 = 64.2: held at 49
    acme = got["US:ACME"][0].id
    assert es.get_llm(acme)["_halt"] == "undisclosed" and es.get_event(acme)["score"] == 49.0
    assert run([t1, m1]) and len(calls) == 1                              # cached: the same notice, nothing new

    # the 8-K lands the same day: the verdict was about a notice without a cause — judged again, no ceiling
    got = run([t1, m1, filing("ACME", "Item 1.03 Bankruptcy or Receivership", "破产重整")])
    assert len(calls) == 2 and not any(n in calls[1][0] for n in markets.HALT_NOTES.values())
    bd = got["US:ACME"][1]
    assert bd.total == round(0.4 * 72.7 + 0.6 * 80, 1) == 77.1 and "halt_cap" not in bd.penalties
    assert es.get_llm(acme)["_halt"] == "undisclosed+" and got["US:APVO"][1].total == 20.0
    store.close()


def test_a_verdict_from_the_old_prompt_stands_except_on_a_lone_notice_without_a_cause(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_STORY_MERGE", "0")
    store = Store(str(tmp_path / "o.db"))
    es = EventStore(store)
    for name in ("ST龙元", "TANH", "ACME", "川控股"):
        save(store, es, *CASES[name])
    save(store, es, filler_items(0), FILLER[0][3])
    items = [it for name in ("ST龙元", "TANH", "ACME", "川控股") for it in CASES[name][0]] + filler_items(0)
    monkeypatch.setattr(markets, "judge", lambda ev, bd, lens: pytest.fail(ev.title) if "01420" not in ev.title else None)
    scored = {e.entities[0]: b.total for e, b in markets.run_boards(items, store, es, NOW, Config(), False, [], use_llm=True)[1]}
    # the model is down for 川控股: its card stands on the rule score, not on the old 62
    assert scored == {"CN:600491": 65.8, "US:TANH": 63.9, "US:ACME": 70.1, "HK:01420": 42.5, "US:FILL00": 73.5}
    store.close()
