"""Story merge on the cn / stocks / crypto boards (stories.market_*): one event, one card; different events,
days or tickers never."""

import json
from datetime import datetime, timedelta, timezone

from firstsignal import markets, stories
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem, ScoreBreakdown
from firstsignal.storage import Store

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def it(i, title, board="cn", hours=2, entity="", source="baidu_hot", url=None, **m):
    return RawItem(source=source, layer="fact", external_id=str(i), url=url or f"https://hot.test/{board}/{i}",
                   title=title, published_at=NOW - timedelta(hours=hours), fetched_at=NOW,
                   metrics={"board": board, "entity": entity, **m})


def answer(same=True, conf=95, stage=False):
    return json.dumps({"object_a": "a", "object_b": "b", "same_object": same, "same_topic": same, "same_event": same,
                       "different_stage": stage, "confidence": conf, "story": "s" if same else "", "reason": "r"})


def _save(store, board, events, verdicts=None):
    es = EventStore(store)
    es.save_events([(ev, ScoreBreakdown(total=50 + i)) for i, ev in enumerate(events)], board, NOW)
    for ev in events:
        if verdicts and ev.id in verdicts:
            es.set_llm(ev.id, {"headline_zh": verdicts[ev.id]})
    return es


def _events(items, board="cn"):
    return markets.cluster_market(items, markets.MarketLens.load(board))


def _singles(items, board="cn"):
    """One event per post (posts that came in different runs; cluster() would fold near-identical titles)."""
    from firstsignal.cluster import build_event
    out = []
    for i in items:
        ev = build_event(i.url.split("//")[1], [i])
        ev.board = board
        out.append(ev)
    return out


# a realistic corpus: words every hot-list title uses are common, not evidence
FILLER = [it(100 + i, f"第{i}条热榜：某地{i}号新闻引发热议", source="toutiao_hot", hours=30) for i in range(40)]


def _fps(store, board):
    rows = store.conn.execute("SELECT id, canonical_key, title, score, items_json, llm_json, first_seen FROM events"
                              " WHERE board=?", (board,)).fetchall()
    return [stories.market_fingerprint(r) for r in rows]


def test_market_events_are_keyed_by_each_posts_own_day():
    """A ticker's posts on two UTC days are two events, so the scan window sliding no longer re-keys yesterday's
    card into today's (JUNS 12-17 ⊃ JUNS 12-18)."""
    day1 = it(1, "JUNS 股价异动 +16%", "stocks", hours=15, entity="US:JUNS", source="price_moves")  # 12-19 21:00
    day2 = [it(2, "JUNS 交易暂停", "stocks", hours=10, entity="US:JUNS", source="nasdaq_halts"),
            it(3, "JUNS 8-K: Item 1.01", "stocks", hours=1, entity="US:JUNS", source="sec_edgar")]
    evs = _events([day1, *day2], "stocks")
    assert sorted(e.canonical_key for e in evs) == ["mk:US:JUNS:20261219", "mk:US:JUNS:20261220"]
    assert {len(e.items) for e in evs} == {1, 2}
    # the next run (window slid past 12-19) builds the very same 12-20 event: same key, same id
    again = _events(day2, "stocks")
    assert [e.id for e in again] == [e.id for e in evs if e.canonical_key.endswith("20261220")]


def test_candidates_need_shared_wording_or_ticker_and_never_cross_tickers():
    store = Store(":memory:")
    evs = _singles([
        it(1, "涉“幽灵外卖” 快手平台被罚没4.17亿元", source="wallstcn_live"),
        it(2, "快手涉“幽灵外卖”被罚4.17亿", source="douyin_hot", hours=3),
        it(3, "哈尔滨濒死猪肉事件挂牌督办", source="toutiao_hot"),
        *FILLER]) + _events([
        it(4, "TVL 异动：PumpSwap 24h +42%（TVL $204M，Dexs）", "crypto", 30, "COIN:PUMP", "defillama"),
        it(5, "TVL 异动：DODO AMM 24h +57%（TVL $22M，Dexs）", "crypto", 30, "DEFI:DODO AMM", "defillama"),
        it(6, "TVL 异动：PumpSwap 24h +42%（TVL $204M，Dexs）", "crypto", 6, "COIN:PUMP", "defillama"),
        it(7, "CoinGecko 热搜第 1：Pump.fun（PUMP） 24h +3%", "crypto", 24 * 6, "COIN:PUMP", "coingecko_trending"),
    ], "crypto")
    _save(store, "cn", [e for e in evs if e.board == "cn"])
    _save(store, "crypto", [e for e in evs if e.board == "crypto"])
    cn = _fps(store, "cn")
    pairs, auto = stories.market_candidates(cn)
    assert not auto and [{a.title, b.title} for a, b, _ in pairs] == [
        {"涉“幽灵外卖” 快手平台被罚没4.17亿元", "快手涉“幽灵外卖”被罚4.17亿"}]
    crypto = _fps(store, "crypto")
    pairs, _ = stories.market_candidates(crypto)
    # PumpSwap +42% twice (two days, same ticker) is asked; DODO (other ticker, same template) never; the
    # PUMP post six days earlier is outside MARKET_HOURS
    assert len(pairs) == 1 and all("PumpSwap" in x.title for x in pairs[0][:2])
    assert "同一标的 pump" in pairs[0][2]


def test_board_run_merges_keeps_the_anchor_verdict_and_leaves_other_boards_alone():
    store = Store(":memory:")
    a, b, c, *fill = _singles([it(1, "涉“幽灵外卖” 快手平台被罚没4.17亿元", source="wallstcn_live"),
                               it(2, "快手涉“幽灵外卖”被罚4.17亿", source="douyin_hot", hours=3),
                               it(3, "快手平台涉「幽灵外卖」案被罚没 4.17 亿元，哪些信息值得关注？", source="zhihu_hot", hours=4),
                               *FILLER])
    es = _save(store, "cn", [a, b, c, *fill], {b.id: "快手涉幽灵外卖被罚没4.17亿元"})
    asked = []

    def call(prompt, **kw):
        asked.append(prompt)
        assert "国内热榜" in prompt and "包含的消息" in prompt  # the board's own rules and the posts
        return answer()

    st = stories.Stories(store.conn).run(NOW, board="cn", call=call)
    assert st["merged"] == 2 and len(asked) == 3
    cards = [x for x in es.list_events(board="cn") if "幽灵" in x["title"]]
    assert [x["id"] for x in cards] == [b.id]  # the one with a verdict
    assert len(cards[0]["items"]) == 3 and cards[0]["llm"]["headline_zh"].startswith("快手")
    s = stories.Stories(store.conn)
    assert s.links("tech") == {} and set(s.links("cn")) == {a.canonical_key, c.canonical_key}
    # nothing is asked twice; the tech pass sees none of it
    assert s.run(NOW, board="cn", call=call)["asked"] == 0 and s.run(NOW, call=call)["candidates"] == 0


def test_judge_said_apart_blocks_a_chain():
    """A~B and B~C do not make A~C when the judge called A/C different (a trending card and a TVL card)."""
    store = Store(":memory:")
    evs = _events([it(1, "Lighter 甲 热搜第11", "crypto", 40, "COIN:LIT", "coingecko_trending"),
                   it(2, "Lighter 乙 TVL +33%", "crypto", 20, "COIN:LIT", "defillama"),
                   it(3, "Lighter 丙 TVL +33%", "crypto", 2, "COIN:LIT", "defillama")], "crypto")
    _save(store, "crypto", evs)
    key = {m: next(e.canonical_key for e in evs if m in e.title) for m in "甲乙丙"}

    def call(prompt, **kw):
        if "甲" in prompt and "丙" in prompt:
            return answer(same=False, conf=90)
        return answer(conf=92 if "甲" in prompt else 88)  # 甲~乙 is the surer pair, so it joins first

    st = stories.Stories(store.conn).run(NOW, board="crypto", call=call)
    assert st["asked"] == 3 and st["confirmed"] == 2
    assert stories.Stories(store.conn).links("crypto") in ({key["甲"]: key["乙"]}, {key["乙"]: key["甲"]})


def test_contained_pairs_are_judged_on_their_verdicts_not_their_post_lists():
    """An old lump (US and UK retail sales in one card) holds the other card's post; shown the list the judge
    answered "B's post is in A, same". Such pairs see title / headline / summary only."""
    store = Store(":memory:")
    us = it(1, "US RETAIL SALES MOM ACTUAL 0%", "stocks", 50, source="telegram", url="https://t.me/fj/1")
    uk = it(2, "UK RETAIL SALES MOM ACTUAL 0.3%", "stocks", 2, source="telegram", url="https://t.me/fj/2")
    from firstsignal.cluster import build_event
    lump, single = build_event("t.me/fj/1", [us, uk]), build_event("t.me/fj/2", [uk])
    for e in (lump, single):
        e.board = "stocks"
    _save(store, "stocks", [lump, single])
    seen = []
    stories.Stories(store.conn).run(NOW, board="stocks", call=lambda p, **kw: (seen.append(p), answer(False, 90))[1])
    assert len(seen) == 1 and "包含的消息" not in seen[0] and "UK RETAIL" in seen[0]


def test_a_member_that_grew_is_released_and_judged_again():
    store = Store(":memory:")
    a, b = _singles([it(1, "Gala 跨链桥被黑，损失约 463 万美元", "crypto", 6, source="crypto_news"),
                     it(2, "Gala Games 遭攻击损失 450 万美元", "crypto", 2, source="crypto_news")], "crypto")
    es = _save(store, "crypto", [a, b])
    s = stories.Stories(store.conn)
    s.run(NOW, board="crypto", call=lambda p, **kw: answer())
    member = next(k for k in s.links("crypto"))
    ev = next(e for e in (a, b) if e.canonical_key == member)
    assert s.release_grown("crypto", [ev]) == 0  # nothing new: stays folded
    grown = ev.model_copy(update={"items": ev.items + [it(9, "Gala 宣布赔付方案", "crypto", 1, source="crypto_news")]})
    assert s.release_grown("crypto", [grown]) == 1
    assert s.links("crypto") == {} and not store.conn.execute(
        "SELECT 1 FROM story_pairs WHERE ? IN (a, b)", (member,)).fetchone()


def test_run_boards_hides_a_rebuilt_member_again_and_never_pushes_it(tmp_path):
    store = Store(str(tmp_path / "b.db"))
    es = EventStore(store)
    # one ticker's event on both sides of midnight UTC: two day-keyed events, one story
    items = [it(1, "JUNS 8-K: Item 1.01 Entry into a Material Definitive Agreement", "stocks", 13, "US:JUNS", "sec_edgar"),
             it(2, "JUNS 日线异动 +219.7%", "stocks", 11, "US:JUNS", "polygon_movers")]
    sent = []

    class Sink:
        name = "t"

        def send(self, card, title=""):
            sent.append(card.event_id)

    from firstsignal import llm
    calls = []
    orig = llm._call
    llm._call = lambda p, *a, **kw: (calls.append(p), answer())[1]
    configured = llm.configured
    llm.configured = lambda: True
    try:
        stats, _, _ = markets.run_boards(items, store, es, NOW, Config(), False, [Sink()], use_llm=False)
        st = stats["stocks"]["story_merge"]
        assert st["merged"] == 0 and st["asked"] == 0  # use_llm off: nothing asked
        stats, _, _ = markets.run_boards(items, store, es, NOW, Config(), False, [Sink()], use_llm=True)
        assert stats["stocks"]["story_merge"]["merged"] == 1 and len(es.list_events(board="stocks")) == 1
        n = len(calls)
        # the next run builds the member again (saving clears its mark): hidden again, nothing re-asked
        stats, _, _ = markets.run_boards(items, store, es, NOW + timedelta(hours=1), Config(), False, [Sink()],
                                         use_llm=True)
        assert len(es.list_events(board="stocks")) == 1 and stats["stocks"]["story_merge"]["asked"] == 0
        member = next(iter(stories.Stories(store.conn).links("stocks")))
        assert all(eid != markets.build_event(member, items).id for eid in sent[-2:])
        assert len([c for c in calls[n:] if c.startswith("下面两条情报")]) == 0
    finally:
        llm._call, llm.configured = orig, configured


def test_repost_by_the_same_author_needs_less_confidence_but_a_series_does_not():
    from firstsignal.cluster import build_event
    body = ("I always text myself links, notes and photos, so I made an offline app for that. " * 4)
    a = build_event("r/1", [RawItem(source="reddit", layer="primary", external_id="1", url="https://reddit.test/1",
                                    title="Anyone else use their own chat as a place to dump things? I made an app",
                                    text=body, author="ant", published_at=NOW - timedelta(hours=40), fetched_at=NOW)])
    b = build_event("r/2", [RawItem(source="reddit", layer="primary", external_id="2", url="https://reddit.test/2",
                                    title="Anyone else use their own chat as a place to dump things?", text=body + " v2",
                                    author="ant", published_at=NOW - timedelta(hours=2), fetched_at=NOW)])
    store = Store(":memory:")
    store.upsert_items(a.items + b.items)
    _save(store, "tech", [a, b])
    st = stories.Stories(store.conn).run(NOW, call=lambda p, **kw: answer(conf=78))
    assert st["confirmed"] == 1  # 78 < 85, but a repost
    digest = [build_event(f"d/{i}", [RawItem(source="x", layer="primary", external_id=f"d{i}", url=f"https://d.test/{i}",
                                             title=f"Horizon Summary: 2026-12-1{i} (ZH)", text=f"today {i} " * 40 + str(i) * 300,
                                             author="digest", published_at=NOW - timedelta(hours=10 * i), fetched_at=NOW)])
              for i in (1, 2)]
    fa, fb = (stories.fingerprint(r, {e.items[0].url: e.items[0].text for e in digest}) for r in _save(
        Store(":memory:"), "tech", digest).conn.execute(
        "SELECT id, canonical_key, title, score, items_json, llm_json, first_seen FROM events"))
    assert not stories.is_repost(fa, fb)


def test_old_link_tables_migrate_as_tech():
    store = Store(":memory:")
    store.conn.executescript("""CREATE TABLE story_pairs (a TEXT NOT NULL, b TEXT NOT NULL, same INTEGER NOT NULL,
        confidence INTEGER, story TEXT, reason TEXT, signals TEXT, model TEXT, created_at TEXT NOT NULL, PRIMARY KEY (a, b));
        CREATE TABLE story_links (member TEXT PRIMARY KEY, anchor TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO story_links VALUES ('m', 'a', 'x');""")
    s = stories.Stories(store.conn)
    assert s.links() == {"m": "a"} and s.links("cn") == {}


def test_a_hot_topic_is_one_card_and_old_strict_answers_are_asked_again():
    """方向盘加热 (2026-12-22): a hot search, the maker's answer and a 知乎 question, judged apart by the strict prompt."""
    store = Store(":memory:")
    evs = _singles([it(1, "方向盘加热单独花钱引热议", source="toutiao_hot"),
                    it(2, "车企回应方向盘加热只给2次试用", source="toutiao_hot", hours=3), *FILLER])
    _save(store, "cn", evs)
    s = stories.Stories(store.conn)
    a, b = sorted(e.canonical_key for e in evs if "方向盘" in e.title)
    store.conn.execute("INSERT INTO story_pairs (a, b, same, confidence, created_at, board, judged_same)"
                       " VALUES (?,?,0,72,'x','cn',0)", (a, b))
    asked = []

    def call(prompt, **kw):
        asked.append(prompt)
        return json.dumps({"same_topic": "方向盘" in prompt, "digest": False, "confidence": 80})

    st = s.run(NOW, board="cn", call=call)
    assert st["merged"] == 1 and "同一个热点" in asked[0]
    n = len(asked)
    s.run(NOW, board="cn", call=call)
    assert len(asked) == n


def test_a_shared_product_name_is_a_candidate_and_a_digest_never_joins():
    store = Store(":memory:")
    _save(store, "cn", _singles([it(1, "深夜炸场！OpenAI发布模型GPT-Ada"), it(2, "GPT-Ada让机器人20分钟学会弹钢琴", hours=5), *FILLER]))
    fps = _fps(store, "cn")
    assert any("GPT-Ada" in a.title and "GPT-Ada" in b.title for a, b, _ in stories.news_candidates(fps)[0])
    d = stories.confirm(fps[0], fps[1], lambda *a, **k: '{"same_topic": true, "digest": true, "confidence": 95}', "cn")
    assert d["same"] is False


def test_boards_keep_their_own_links_for_the_same_url():
    store = Store(":memory:")
    s = stories.Stories(store.conn)
    for board, anchor in (("tech", "x"), ("u:2", "y")):
        store.conn.execute("INSERT OR REPLACE INTO story_links VALUES ('m',?,'t',?)", (anchor, board))
    assert s.links("tech") == {"m": "x"} and s.links("u:2") == {"m": "y"}
