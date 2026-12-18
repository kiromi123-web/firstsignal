"""Tech board: a prediction-market question never becomes an event of its own, only evidence inside a topic."""

from datetime import datetime, timedelta, timezone

from firstsignal.config import Config, Thresholds
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem
from firstsignal.pipeline import run
from firstsignal.sources.base import Source
from firstsignal.storage import Store

NOW = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)


def _it(source, n, title, board="tech"):
    return RawItem(source=source, layer="hype" if source == "polymarket" else "discussion", external_id=f"{source}-{n}",
                   url=f"https://{source}.test/{n}", title=title, published_at=NOW - timedelta(hours=2),
                   metrics={"board": board, "points": 50})


class Fixed(Source):
    name = "fixed"

    def fetch(self, since):
        return [
            _it("hackernews", 1, "Gemini 4 Neon is out and it is fast"),
            _it("v2ex", 2, "Gemini 4 Neon 国内怎么用"),
            _it("polymarket", 3, "Polymarket new market: Gemini 4 Neon released by March?"),      # joins the topic
            _it("polymarket", 4, "Polymarket new market: Best AI Lab on Vals RSI Index end of January?"),  # alone
        ]


def test_polymarket_only_survives_inside_a_topic(tmp_path):
    store = Store(":memory:")
    cfg = Config(db=":memory:", llm=False, thresholds=Thresholds(min_score=60, max_cards=5), sinks=[])
    run(cfg, since=timedelta(hours=48), sources=[Fixed()], sinks=[], store=store, now=NOW)
    events = EventStore(store).list_events(board="tech", limit=50)
    titles = [e["title"] for e in events]
    assert not any("Vals RSI" in t for t in titles)          # the stand-alone question is gone
    topic = [e for e in events if "polymarket" in {i["source"] for i in e["items"]}]
    assert len(topic) == 1 and {i["source"] for i in topic[0]["items"]} == {"hackernews", "v2ex", "polymarket"}
