from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from firstsignal import pipeline
from firstsignal.config import Config, SourceConfig
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem
from firstsignal.pipeline import run
from firstsignal.snapshots import PageSnapshots
from firstsignal.sources import Source
from firstsignal.storage import Store
from firstsignal.web import create_app

NOW = datetime.now(timezone.utc)


class FakeSource(Source):
    name = "hackernews"

    def __init__(self, items):
        self.items = items

    def fetch(self, since):
        return self.items


def item(title, text="", hours_ago=3, **metrics):
    return RawItem(source="hackernews", layer="primary", external_id=title[:20],
                   url=f"https://e.test/{abs(hash(title))}", title=title, text=text,
                   published_at=NOW - timedelta(hours=hours_ago), metrics=metrics)


GOOD = item("Show HN: Waitlist-only self-hosted agent hits $12k MRR",
            "invite only, US-only, needs docker and a credit card; anyone know an alternative?", points=300)
PLAIN = item("Thoughts on writing", "an essay", points=5)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("X_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("FS_DB", raising=False)
    db = str(tmp_path / "fs.db")
    c = Config(db=db, sinks=[], sources=[SourceConfig(name="hackernews"),
                                         SourceConfig(name="x", enabled=False)])
    store = Store(db)
    run(c, since=timedelta(hours=72), sources=[FakeSource([GOOD, PLAIN])], sinks=[], store=store)
    PageSnapshots(store).save("https://openai.com/policies/usage-policies/", "old line\nsame")
    PageSnapshots(store).save("https://openai.com/policies/usage-policies/", "new line\nsame")
    store.close()
    return c


@pytest.fixture
def client(cfg):
    return TestClient(create_app(config=cfg))


def test_api_says_guonei_for_the_home_market(cfg):
    # Text stored before the wording change (and anything a model writes later) reaches the page as 国内.
    import sqlite3
    conn = sqlite3.connect(cfg.db)
    try:
        assert conn.execute("UPDATE events SET title = ?", ("这个产品不对中国大陆开放",)).rowcount > 0
        conn.commit()
    finally:
        conn.close()
    body = TestClient(create_app(config=cfg)).get("/api/events", params={"limit": 1000}).text
    assert "这个产品不对国内开放" in body and "中国大陆" not in body


def test_stats(client):
    s = client.get("/api/stats").json()
    assert s["items"] == 2 and s["events"] == 2 and s["cards"] == 1
    assert s["events_above_min"] == 1 and s["last_run_at"]
    by_name = {x["name"]: x for x in s["sources"]}
    assert by_name["hackernews"]["item_count"] == 2 and by_name["hackernews"]["last_fetch"]
    assert by_name["x"]["missing_env"] == ["X_BEARER_TOKEN"] and by_name["x"]["env_hint"]


def test_events_include_all_scored_and_filter(client):
    all_ev = client.get("/api/events", params={"min_score": 0}).json()["events"]
    assert len(all_ev) == 2 and all_ev[0]["score"] >= all_ev[1]["score"]
    top = all_ev[0]
    assert top["components"] and top["reasons"] and top["items"][0]["url"].startswith("https://")
    assert top["first_source"] == "hackernews" and top["layer_first_seen"]
    assert len(client.get("/api/events", params={"min_score": 60}).json()["events"]) == 1
    assert client.get("/api/events", params={"q": "essay"}).json()["count"] == 0
    assert client.get("/api/events", params={"q": "writing"}).json()["count"] == 1
    assert client.get("/api/events", params={"source": "github"}).json()["count"] == 0
    bt = top["barrier_type"]
    assert all(e["barrier_type"] == bt for e in
               client.get("/api/events", params={"barrier_type": bt}).json()["events"])
    assert client.get("/api/events", params={"limit": 1}).json()["count"] == 1


def test_event_detail_and_404(client):
    top = client.get("/api/events").json()["events"][0]
    d = client.get(f"/api/events/{top['id']}").json()
    assert d["id"] == top["id"] and d["card"]["markdown"] and d["review_due"]
    assert client.get("/api/events/nope").status_code == 404


def test_cards_policy_and_index(client):
    cards = client.get("/api/cards").json()
    assert cards["count"] == 1 and cards["cards"][0]["markdown"]
    pages = {p["url"]: p for p in client.get("/api/policy").json()["pages"]}
    p = pages["https://openai.com/policies/usage-policies/"]
    assert p["status"] == "changed" and "+new line" in p["diff"] and "-old line" in p["diff"]
    assert p["read"] is None and p["changes"] == []  # nothing has read this change yet
    assert client.get("/api/policy/changes").status_code == 404  # the feed strip is gone; changes are events


def test_policy_page_shows_read_rule_changes(cfg):
    url = "https://openai.com/policies/usage-policies/"
    store = Store(cfg.db)
    snaps = PageSnapshots(store)
    ts = [r[0] for r in store.conn.execute("SELECT ts FROM page_snapshots WHERE url=? ORDER BY ts", (url,))]
    snaps.save_read(url, ts[-1], {"substantive": True, "reader": "llm", "kind": "条款", "title_zh": "新增一条禁令",
                                  "what_zh": "新增禁止事项。", "impact_zh": "影响不明", "confidence": "高"})
    snaps.save_read(url, ts[0], {"substantive": False, "reader": "llm", "what_zh": "导航多了一项"})
    store.close()
    client = TestClient(create_app(config=cfg))
    p = {x["url"]: x for x in client.get("/api/policy").json()["pages"]}[url]
    assert p["read"]["substantive"] is True and len(p["changes"]) == 1
    r = client.get("/")
    assert r.status_code == 200 and "FirstSignal" in r.text


def test_run_trigger_with_pipeline_mocked(client, monkeypatch):
    calls = []

    def fake_run(config, since, dry_run, run_id):
        calls.append((dry_run, run_id))
        return {"emitted": 0, "run_id": run_id}

    monkeypatch.setattr(pipeline, "run", fake_run)
    r = client.post("/api/run")
    assert r.status_code == 202
    rid = r.json()["run_id"]
    client.app.state.runner.wait(rid)
    st = client.get(f"/api/runs/{rid}").json()
    assert st["status"] == "done" and st["stats"]["run_id"] == rid
    assert calls == [(False, rid)]
    assert client.get("/api/runs/missing").status_code == 404


def test_dry_run_persists_nothing(tmp_path):
    db = str(tmp_path / "d.db")
    store = Store(db)
    run(Config(db=db, sinks=[]), since=timedelta(hours=72), dry_run=True,
        sources=[FakeSource([GOOD])], sinks=[], store=store)
    assert EventStore(store).list_events() == [] and EventStore(store).last_run() is None
    store.close()
