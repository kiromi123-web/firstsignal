from datetime import datetime, timedelta, timezone

from firstsignal.cluster import cluster
from firstsignal.models import RawItem

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def item(source, layer, url, title, dt, **metrics):
    return RawItem(source=source, layer=layer, external_id=f"{source}-{url}-{title}",
                   url=url, title=title, published_at=dt, metrics=metrics)


def test_groups_by_canonical_key_and_first_seen():
    items = [
        item("hn", "discussion", "https://news.ycombinator.com/item?id=1", "Show HN: Foo",
             T0 + timedelta(hours=2), linked_url="https://github.com/acme/foo"),
        item("github", "fact", "https://github.com/acme/foo", "acme/foo", T0),
        item("reddit", "hype", "https://www.github.com/acme/foo/?utm_source=r", "foo!",
             T0 + timedelta(hours=5)),
    ]
    events = cluster(items)
    assert len(events) == 1
    ev = events[0]
    assert ev.canonical_key == "gh:acme/foo"
    assert ev.first_source == "github"
    assert ev.first_seen == T0
    assert set(ev.layer_first_seen) == {"fact", "discussion", "hype"}
    assert ev.layer_first_seen["discussion"] == T0 + timedelta(hours=2)


def test_tie_prefers_fact_layer():
    items = [
        item("x", "hype", "https://github.com/a/b", "a/b", T0),
        item("github", "fact", "https://github.com/a/b", "a/b", T0),
    ]
    assert cluster(items)[0].first_source == "github"


def test_title_jaccard_merge():
    items = [
        item("blog1", "hype", "https://one.com/p", "Acme launches Quantum Widget beta", T0),
        item("blog2", "hype", "https://two.com/q", "Acme launches Quantum Widget", T0 + timedelta(hours=1)),
        item("blog3", "hype", "https://three.com/r", "Unrelated cooking recipe", T0),
    ]
    events = cluster(items)
    assert len(events) == 2
    sizes = sorted(len(e.items) for e in events)
    assert sizes == [1, 2]


def test_naive_datetime_treated_as_utc():
    items = [item("github", "fact", "https://github.com/a/b", "a/b", datetime(2026, 1, 1))]
    assert cluster(items)[0].first_seen.tzinfo is not None
