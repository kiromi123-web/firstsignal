from datetime import datetime, timedelta, timezone

from firstsignal.models import Card, RawItem, ScoreBreakdown
from firstsignal.storage import Store

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def make_item(ext="1", title="t"):
    return RawItem(source="github", layer="fact", external_id=ext, url="https://github.com/a/b",
                   title=title, published_at=T0, metrics={"stars": 10})


def test_upsert_dedupes(tmp_path):
    s = Store(tmp_path / "fs.db")
    assert s.upsert_items([make_item("1"), make_item("2")]) == 2
    assert s.upsert_items([make_item("1", title="updated")]) == 0
    items = s.items()
    assert len(items) == 2
    assert {i.title for i in items} == {"t", "updated"}
    assert items[0].metrics == {"stars": 10}


def test_velocity_per_day(tmp_path):
    s = Store(tmp_path / "fs.db")
    s.add_snapshot("gh:a/b", "stars", 100, T0)
    s.add_snapshot("gh:a/b", "stars", 150, T0 + timedelta(hours=12))
    now = T0 + timedelta(hours=12)
    assert s.velocity("gh:a/b", "stars", hours=24, now=now) == 100.0
    assert s.velocity("gh:a/b", "stars", hours=1, now=now) is None
    assert s.velocity("gh:x/y", "stars", hours=24, now=now) is None


def test_cards_due(tmp_path):
    s = Store(tmp_path / "fs.db")
    bd = ScoreBreakdown(components={"gap": 0.8}, total=0.8, reasons=["region lock"])
    s.save_card(Card(event_id="e1", lens="barrier_gap", score=0.8, breakdown=bd,
                     markdown="# e1", created_at=T0, review_due=T0 + timedelta(days=7)))
    s.save_card(Card(event_id="e2", lens="barrier_gap", score=0.5, breakdown=bd,
                     markdown="# e2", created_at=T0, review_due=T0 + timedelta(days=30)))
    due = s.due_cards(T0 + timedelta(days=8))
    assert [c.event_id for c in due] == ["e1"]
    assert due[0].breakdown.reasons == ["region lock"]
    s.mark_reviewed("e1", "barrier_gap")
    assert s.due_cards(T0 + timedelta(days=8)) == []
