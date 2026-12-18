from datetime import datetime, timedelta, timezone

import httpx

from firstsignal.config import Config, load_config, parse_since
from firstsignal.models import RawItem
from firstsignal.pipeline import run
from firstsignal.sinks import Sink
from firstsignal.sources import Source, SourceSkipped
from firstsignal.storage import Store

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def item(source, title, text="", hours_ago=3, **metrics):
    return RawItem(source=source, layer="primary", external_id=title[:30], url=f"https://e.test/{source}/{abs(hash(title))}",
                   title=title, text=text, published_at=NOW - timedelta(hours=hours_ago), metrics=metrics)


class FakeSource(Source):
    def __init__(self, name, items=(), exc=None):
        self.name, self.items, self.exc = name, list(items), exc

    def fetch(self, since):
        if self.exc:
            raise self.exc
        return [i for i in self.items if i.published_at >= since]


class ListSink(Sink):
    name = "list"

    def __init__(self):
        super().__init__()
        self.sent = []

    def send(self, card, title=""):
        self.sent.append((card, title))
        return True


GOOD = item("hackernews", "Show HN: Waitlist-only self-hosted agent hits $12k MRR",
            "invite only, US-only, needs docker and a credit card; anyone know an alternative to it?", points=300)
PLAIN = item("hackernews", "Thoughts on writing", "an essay", points=5)
OLD = item("hackernews", "Ancient waitlist tool", "invite only", hours_ago=24 * 10)


def sources():
    return [FakeSource("hackernews", [GOOD, PLAIN, OLD]),
            FakeSource("reddit", exc=SourceSkipped("missing REDDIT_CLIENT_ID")),
            FakeSource("github", exc=httpx.ConnectError("network down"))]


def cfg(**kw):
    return Config(db=":memory:", sources=[], sinks=[], **kw)


def test_dry_run_survives_broken_sources_and_saves_no_cards(capsys):
    store, sink = Store(), ListSink()
    stats = run(cfg(), since=timedelta(hours=72), dry_run=True, sources=sources(), sinks=[sink], store=store, now=NOW)
    assert stats["items"] == {"hackernews": 2}
    assert set(stats["skipped_sources"]) == {"reddit", "github"}
    assert stats["events"] == 2 and stats["scored"] == 2
    assert stats["emitted"] == 1 and stats["sinks"] == ["stdout"]
    assert stats["top"][0]["title"].startswith("Show HN") and stats["top"][0]["score"] >= 60
    assert sink.sent == []  # dry run never touches configured sinks
    assert "Show HN" in capsys.readouterr().out
    assert store.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0


def test_real_run_saves_and_dedupes_cards():
    store, sink = Store(), ListSink()
    run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    assert len(sink.sent) == 1 and sink.sent[0][1].startswith("Show HN")
    assert store.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 1
    again = run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    assert again["emitted"] == 0 and again["already_sent"] == 1 and len(sink.sent) == 1


def test_min_score_and_max_cards():
    store = Store()
    stats = run(cfg(thresholds={"min_score": 0, "max_cards": 1}), since=timedelta(hours=72),
                dry_run=True, sources=sources(), store=store, now=NOW)
    assert stats["above_min"] == 2 and stats["emitted"] == 1
    stats = run(cfg(thresholds={"min_score": 101}), since=timedelta(hours=72),
                dry_run=True, sources=sources(), store=store, now=NOW)
    assert stats["emitted"] == 0


def test_example_config_and_since():
    c = load_config("firstsignal.example.yaml")
    assert c.thresholds.min_score == 60 and c.thresholds.max_cards == 5
    names = [s.name for s in c.enabled_sources]
    assert names[:3] == ["hackernews", "github", "policy_watch"] and len(names) == len(set(names))
    assert {"x", "reddit_arctic", "sec_edgar", "baidu_hot", "google_news", "exchange_listings"} <= set(names)
    from firstsignal.sources import REGISTRY
    assert all(n in REGISTRY for n in names)
    assert c.lens_path().is_file()
    assert parse_since("48h") == timedelta(hours=48) and parse_since("7d") == timedelta(days=7)


def test_llm_verdicts_are_cached_between_runs(monkeypatch):
    from firstsignal import llm
    calls = []
    monkeypatch.setattr(llm, "configured", lambda: True)

    def fake_enrich(ev, bd, client=None):
        calls.append(ev.id)
        return {"opportunity_score": 90, "barrier_type": "访问门槛", "one_liner_zh": "a",
                "barrier_desc_zh": "b", "bridge_ideas_zh": ["c"], "risk_zh": "d"}

    monkeypatch.setattr(llm, "enrich", fake_enrich)
    from firstsignal import zh_check
    monkeypatch.setattr(zh_check, "check", lambda terms, client=None, **kw: {"backend": "fake", "term": "x", "total": 0,
                                                                      "first_seen": None, "last_seen": None, "examples": []})
    store, sink = Store(":memory:"), ListSink()
    first = run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    n = len(calls)
    second = run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    assert n >= 1 and first["llm_calls"] == n
    assert len(calls) == n and second["llm_calls"] == 0 and second["llm_cached"] >= n


def test_outdated_verdict_still_scores_then_gets_upgraded(monkeypatch):
    from firstsignal import llm, zh_check
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(zh_check, "check", lambda terms, client=None, **kw: None)
    calls = []

    def fake_enrich(ev, bd, client=None):
        calls.append(ev.id)
        return {"opportunity_score": 90, "barrier_type": "访问门槛", "one_liner_zh": "a",
                "barrier_desc_zh": "b", "bridge_ideas_zh": ["c"], "risk_zh": "d"}

    monkeypatch.setattr(llm, "enrich", fake_enrich)
    store, sink = Store(":memory:"), ListSink()
    run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    n = len(calls)
    monkeypatch.setattr(llm, "VERDICT_VERSION", 99)  # prompt changed → cached verdicts are outdated
    monkeypatch.setenv("FS_LLM_TRIAGE", "0")          # no budget: must still reuse old verdicts for scoring
    again = run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    assert len(calls) == n and again["llm_cached"] >= n and again["llm_calls"] == 0
    monkeypatch.setenv("FS_LLM_TRIAGE", "5")          # budget available → outdated ones get re-judged
    third = run(cfg(), since=timedelta(hours=72), sources=sources(), sinks=[sink], store=store, now=NOW)
    assert third["llm_calls"] >= 1 and len(calls) > n
