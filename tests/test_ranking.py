"""Feed time decay: display score = score × 0.5^(hours since last activity / board half-life)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from firstsignal import ranking
from firstsignal.config import Config, SourceConfig
from firstsignal.eventstore import EventStore
from firstsignal.storage import Store
from firstsignal.web import create_app

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for b in ("TECH", "STOCKS", "CN", "CRYPTO", "CUSTOM"):
        monkeypatch.delenv(f"FS_HALF_LIFE_{b}", raising=False)


def put(es, eid, score, board="tech", first_h=0.0, item_hs=None, key=None, now=NOW):
    """first_h / item_hs: hours before NOW of first_seen and of each item's published_at."""
    item_hs = [first_h] if item_hs is None else item_hs
    items = [{"source": "hackernews", "layer": "primary", "url": f"https://e.test/{eid}/{i}", "title": eid,
              "published_at": (now - timedelta(hours=h)).isoformat().replace("+00:00", "Z") if h is not None else None}
             for i, h in enumerate(item_hs)]
    with es.conn:
        es.conn.execute(
            """INSERT INTO events (id, canonical_key, title, score, barrier_type, breakdown_json, first_seen,
               first_source, layer_first_seen_json, items_json, lens, updated_at, board)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid, key or f"https://e.test/{eid}", eid, score, "无", "{}", (now - timedelta(hours=first_h)).isoformat(),
             "hackernews", "{}", json.dumps(items), board, now.isoformat(), board))


@pytest.fixture
def es(tmp_path):
    return EventStore(Store(str(tmp_path / "fs.db")))


# ── decay math ──

def test_decay_halves_per_half_life():
    assert ranking.decay(0, 24) == 1.0
    assert ranking.decay(24, 24) == pytest.approx(0.5)
    assert ranking.decay(72, 24) == pytest.approx(0.125)
    assert ranking.decay(-5, 24) == 1.0  # item stamped in the future: no boost


def test_display_score_uses_board_half_life():
    ev = {"score": 80, "board": "stocks", "first_seen": (NOW - timedelta(hours=24)).isoformat(), "items": []}
    assert ranking.display_score(ev, NOW) == pytest.approx(40)
    assert ranking.display_score(ev | {"board": "tech"}, NOW) == pytest.approx(80 * 0.5 ** (24 / 144))
    assert ev["score"] == 80  # never touched


def test_half_lives_per_board(monkeypatch):
    assert ranking.half_life_hours("stocks") == 24
    assert ranking.half_life_hours("cn") == 24
    assert ranking.half_life_hours("crypto") == 48
    assert ranking.half_life_hours("tech") == 144
    assert ranking.half_life_hours("u:7") == 72
    assert ranking.half_life_hours(None) == 144
    monkeypatch.setenv("FS_HALF_LIFE_TECH", "96")
    monkeypatch.setenv("FS_HALF_LIFE_CUSTOM", "12")
    monkeypatch.setenv("FS_HALF_LIFE_CRYPTO", "nonsense")
    monkeypatch.setenv("FS_HALF_LIFE_CN", "0")
    assert ranking.half_life_hours("tech") == 96
    assert ranking.half_life_hours("u:3") == 12
    assert ranking.half_life_hours("crypto") == 48  # bad value → default
    assert ranking.half_life_hours("cn") == 24      # non-positive → default


def test_last_activity_is_newest_item_else_first_seen():
    ev = {"first_seen": "2026-12-10T00:00:00+00:00",
          "items": [{"published_at": "2026-12-10T00:00:00Z"}, {"published_at": "2026-12-17T08:00:00.5Z"},
                    {"published_at": "2026-12-12T00:00:00+00:00"}, {"published_at": None}]}
    assert ranking.last_activity(ev) == datetime(2026, 12, 17, 8, 0, 0, 500000, tzinfo=timezone.utc)
    assert ranking.last_activity({"first_seen": "2026-12-10T00:00:00+00:00", "items": [{}]}) == \
        datetime(2026, 12, 10, tzinfo=timezone.utc)


def test_topic_with_new_items_does_not_decay():
    old_first = (NOW - timedelta(days=6)).isoformat()
    live = {"score": 70, "board": "tech", "first_seen": old_first,
            "items": [{"published_at": old_first}, {"published_at": (NOW - timedelta(minutes=5)).isoformat()}]}
    stale = {"score": 70, "board": "tech", "first_seen": old_first, "items": [{"published_at": old_first}]}
    assert ranking.display_score(live, NOW) == pytest.approx(70, rel=1e-3)
    assert ranking.display_score(stale, NOW) == pytest.approx(35)


# ── list_events ──

def test_hot_sort_puts_fresh_lead_above_old_high_score(es):
    put(es, "old-high", 80, first_h=6 * 144)   # 6 half-lives → 1.25
    put(es, "fresh", 55, first_h=1)
    put(es, "old-topic-live", 65, first_h=200, item_hs=[200, 2], key="topic:x")
    ids = [e["id"] for e in es.list_events(sort="hot", now=NOW)]
    assert ids == ["old-topic-live", "fresh", "old-high"]
    ev = es.list_events(sort="hot", now=NOW)[0]
    assert ev["score"] == 65 and ev["display_score"] < 65 and ev["last_active"].startswith("2026-12-18T10:00")
    assert ev["half_life_h"] == ranking.half_life_hours("tech")   # the card explains 热度 = 原分 × 0.5^(h / half-life)


def test_score_sort_matches_old_behaviour(es):
    put(es, "a", 50, first_h=1)
    put(es, "b", 80, first_h=500)
    put(es, "c", 80, first_h=10)   # tie on score → newer first_seen first
    put(es, "d", 20, first_h=0)
    ids = [e["id"] for e in es.list_events(sort="score", now=NOW)]
    assert ids == ["c", "b", "a", "d"]
    assert [e["id"] for e in es.list_events(now=NOW)] == ids  # default stays "score" for briefs/picks/chat
    old_sql = es.conn.execute("SELECT id FROM events ORDER BY score DESC, first_seen DESC").fetchall()
    assert [r[0] for r in old_sql] == ids
    assert [e["id"] for e in es.list_events(sort="score", limit=2, now=NOW)] == ["c", "b"]


def test_new_sort_by_first_seen(es):
    put(es, "a", 90, first_h=50)
    put(es, "b", 10, first_h=1)
    put(es, "c", 40, first_h=5)
    assert [e["id"] for e in es.list_events(sort="new", now=NOW)] == ["b", "c", "a"]


def test_limit_cuts_after_hot_sort(es):
    # 30 old high scorers outrank the fresh ones on stored score; a cut-before-sort would return only old ones
    for i in range(30):
        put(es, f"old{i}", 90 - i * 0.1, board="stocks", first_h=24 * 5)   # ≈ 2.8 after 5 half-lives
    for i in range(5):
        put(es, f"new{i}", 40 + i, board="stocks", first_h=1)
    got = es.list_events(board="stocks", sort="hot", limit=5, now=NOW)
    assert [e["id"] for e in got] == ["new4", "new3", "new2", "new1", "new0"]
    full = es.list_events(board="stocks", sort="hot", limit=1000, now=NOW)
    assert [e["id"] for e in full][:5] == [e["id"] for e in got]
    assert len(full) == 35
    # the early stop must not drop anything that belongs in the top-k
    for k in (1, 3, 7, 20, 34):
        assert [e["id"] for e in es.list_events(board="stocks", sort="hot", limit=k, now=NOW)] == \
            [e["id"] for e in full][:k]


def test_hot_respects_filters_and_board(es):
    put(es, "t1", 60, board="tech", first_h=1)
    put(es, "s1", 60, board="stocks", first_h=1)
    put(es, "t2", 30, board="tech", first_h=1)
    assert [e["id"] for e in es.list_events(board="tech", sort="hot", min_score=50, now=NOW)] == ["t1"]
    assert [e["id"] for e in es.list_events(board="tech", sort="hot", q="t2", now=NOW)] == ["t2"]


# ── API ──

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("FS_DB", raising=False)
    db = str(tmp_path / "api.db")
    es = EventStore(Store(db))
    now = datetime.now(timezone.utc)  # the API decays against the real clock
    put(es, "old-high", 85, first_h=24 * 30, now=now)
    put(es, "fresh-mid", 52, first_h=0.5, now=now)
    put(es, "fresh-low", 30, first_h=0.2, now=now)
    es.conn.close()
    cfg = Config(db=db, sinks=[], sources=[SourceConfig(name="hackernews")])
    return TestClient(create_app(config=cfg))


def test_api_default_is_hot_and_score_unchanged(client):
    r = client.get("/api/events", params={"min_score": 0}).json()
    assert r["sort"] == "hot"
    assert [e["id"] for e in r["events"]] == ["fresh-mid", "fresh-low", "old-high"]
    assert r["events"][2]["score"] == 85 and r["events"][2]["display_score"] == pytest.approx(85 / 32, abs=0.01)
    byscore = client.get("/api/events", params={"min_score": 0, "sort": "score"}).json()["events"]
    assert [e["id"] for e in byscore] == ["old-high", "fresh-mid", "fresh-low"]
    new = client.get("/api/events", params={"min_score": 0, "sort": "new"}).json()["events"]
    assert [e["id"] for e in new] == ["fresh-low", "fresh-mid", "old-high"]
    one = client.get("/api/events", params={"min_score": 0, "limit": 1}).json()["events"]
    assert [e["id"] for e in one] == ["fresh-mid"]   # cut after the decayed sort
    assert client.get("/api/events", params={"sort": "bogus"}).status_code == 422


def test_stats_score_hist_counts_whole_board(client):
    s = client.get("/api/stats", params={"board": "tech"}).json()
    assert s["score_hist"] == {"85": 1, "52": 1, "30": 1}
    assert sum(c for k, c in s["score_hist"].items() if int(k) >= 50) == 2


def test_chat_board_context_follows_feed_order(es):
    from firstsignal import chat
    now = datetime.now(timezone.utc)
    put(es, "old-high", 85, first_h=24 * 30, now=now)
    put(es, "fresh-mid", 52, first_h=0.5, now=now)
    put(es, "fresh-low", 30, first_h=0.2, now=now)
    order = lambda text: [i for i in ("old-high", "fresh-mid", "fresh-low") if i in text]
    pos = lambda text: sorted(order(text), key=text.index)
    _, hot = chat.build_context(es, {"kind": "board", "board": "tech"})          # default = feed default
    assert pos(hot) == ["fresh-mid", "fresh-low", "old-high"] and "按热度" in hot
    _, sc = chat.build_context(es, {"kind": "board", "board": "tech", "sort": "score"})
    assert pos(sc) == ["old-high", "fresh-mid", "fresh-low"]
    _, th = chat.build_context(es, {"kind": "board", "board": "tech", "sort": "hot", "min_score": 50})
    assert pos(th) == ["fresh-mid", "old-high"] and "≥50" in th
    _, bad = chat.build_context(es, {"kind": "board", "board": "tech", "sort": "drop table", "min_score": "x"})
    assert pos(bad) == pos(hot)


# ── 按最新 + threshold: filter before the cut ──

def test_new_with_threshold_keeps_old_high_scorers(tmp_path, monkeypatch):
    """1000 newest events are all low-score chatter; the ≥50 leads are older. With the threshold on the server they
    still show under 按最新, newest first — and 按热度 / 按分数 return what they did before."""
    monkeypatch.delenv("FS_DB", raising=False)
    db = str(tmp_path / "new.db")
    es = EventStore(Store(db))
    now = datetime.now(timezone.utc)
    for i in range(1005):
        put(es, f"noise{i}", 10 + (i % 30), first_h=0.01 * i + 0.1, now=now)  # last ~10h, all < 50
    put(es, "lead-3d", 72, first_h=72, now=now)
    put(es, "lead-10d", 88, first_h=240, now=now)
    put(es, "lead-1d", 55, first_h=24, now=now)
    put(es, "below", 49.9, first_h=30, now=now)
    es.conn.close()
    client = TestClient(create_app(config=Config(db=db, sinks=[], sources=[SourceConfig(name="hackernews")])))
    get = lambda **p: client.get("/api/events", params={"board": "tech", "limit": 1000, **p}).json()["events"]

    # the old bug: min_score 0 + 1000 newest → no lead survives the cut
    assert not [e for e in get(sort="new", min_score=0) if e["score"] >= 50]
    # threshold applied on the server: every lead, first_seen newest → oldest, nothing below 50
    new = get(sort="new", min_score=50)
    assert [e["id"] for e in new] == ["lead-1d", "lead-3d", "lead-10d"]
    assert all(e["score"] >= 50 for e in new)
    fs = [e["first_seen"] for e in new]
    assert fs == sorted(fs, reverse=True)

    # 按分数 / 按热度 are what the feed requested before (min_score 0) and match the store directly
    es2 = EventStore(Store(db))
    for sort in ("score", "hot"):
        api_ids = [e["id"] for e in get(sort=sort, min_score=0)]
        store_ids = [e["id"] for e in es2.list_events(board="tech", min_score=0, limit=1000, sort=sort)]
        assert api_ids == store_ids, sort
    assert [e["id"] for e in get(sort="score", min_score=0)][:3] == ["lead-10d", "lead-3d", "lead-1d"]


def test_feed_query_node():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node not installed (run tests/js/feedquery.test.mjs in node:22-alpine)")
    f = Path(__file__).resolve().parent / "js/feedquery.test.mjs"
    r = subprocess.run(["node", "--test", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
