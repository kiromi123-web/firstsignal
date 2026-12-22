"""Reddit via Apify: parsing, incremental start, and above all the spending limits."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from firstsignal.sources import REGISTRY, SourceSkipped
from firstsignal.storage import Store

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(hours=48)
GROUP = {"name": "hourly", "subreddits": ["SaaS", "SideProject"], "every_hours": 0, "max_posts": 10}


def post(i, **kw):
    return {"kind": "post", "id": f"p{i}", "title": f"Hit $2k MRR with my invoice tool, take {i}", "body": "how it went, in detail",
            "created_utc": NOW.isoformat(), "permalink": f"/r/SaaS/comments/p{i}/x/", "subreddit": "SaaS", "score": 3,
            "num_comments": 1, **kw}


class Apify:
    def __init__(self, rows=(), status="SUCCEEDED", http=201):
        self.rows, self.status, self.http, self.starts = list(rows), status, http, []

    def __call__(self, req):
        assert req.headers["authorization"] == "Bearer tok" and "tok" not in str(req.url)
        if req.method == "POST" and req.url.path.endswith("/runs"):
            if self.http != 201:
                return httpx.Response(self.http, json={"error": {"type": "limit"}})
            self.starts.append((dict(req.url.params), json.loads(req.content)))
            return httpx.Response(201, json={"data": {"id": "r1", "status": "RUNNING"}})
        if "/datasets/" in req.url.path:
            return httpx.Response(200, json=self.rows)
        return httpx.Response(200, json={"data": {"id": "r1", "status": self.status, "defaultDatasetId": "d1",
                                                  "usageTotalUsd": 0.0}})


def source(api, store, **cfg):
    return REGISTRY["reddit_apify"]({"groups": [GROUP], "poll_seconds": 0, **cfg}, store=store, token="tok",
                                    client=httpx.Client(transport=httpx.MockTransport(api)))


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "a.db"))


def test_needs_token():
    with pytest.raises(SourceSkipped):
        REGISTRY["reddit_apify"]({}, token="").fetch(SINCE)


def test_parses_filters_and_shares_ids_with_arctic(store):
    api = Apify([post(1, url_overridden_by_dest="https://invoice.example"), post(2, over_18=True),
                 post(3, is_deleted_or_removed=True), post(4, title="hi", body=""), {"kind": "comment", "id": "c"}])
    items = source(api, store).fetch(SINCE)
    assert [(i.source, i.external_id) for i in items] == [("reddit_arctic", "p1")]
    assert items[0].url == "https://www.reddit.com/r/SaaS/comments/p1/x/"
    assert items[0].metrics["linked_url"] == "https://invoice.example"


def test_asks_only_for_posts_since_the_last_run_with_a_charge_limit(store):
    api = Apify([post(1)])
    src = source(api, store)
    src.fetch(SINCE)
    src.fetch(SINCE)
    (p1, b1), (_, b2) = api.starts
    assert float(p1["maxTotalChargeUsd"]) == pytest.approx(21 * 0.00149, abs=1e-4)
    assert b1["maxPosts"] == 10 and b1["scrapeComments"] is False
    assert b2["dateFrom"] > b1["dateFrom"]
    assert b1["dateFrom"] >= f"{NOW - timedelta(hours=24, minutes=1):%Y-%m-%dT%H:%M}"  # never a 48h backfill


def test_stops_for_the_day_at_the_budget(store):
    api = Apify([post(i) for i in range(10)])
    src = source(api, store, daily_usd=0.03)
    src.fetch(SINCE)
    src.fetch(SINCE)
    assert src.spent_today(datetime.now(timezone.utc)) == pytest.approx(0.0298)
    assert float(api.starts[1][0]["maxTotalChargeUsd"]) <= 0.0152  # only what is left of the day
    with pytest.raises(SourceSkipped, match="上限"):
        src.fetch(SINCE)
    assert len(api.starts) == 2


def test_failed_run_counts_money_and_does_not_move_the_start(store):
    api = Apify([post(1)], status="FAILED")
    src = source(api, store)
    with pytest.raises(RuntimeError):
        src.fetch(SINCE)
    assert src.spent_today(datetime.now(timezone.utc)) == pytest.approx(0.00149)
    assert store.conn.execute("SELECT COUNT(*) FROM metric_snapshots WHERE key='reddit_apify:hourly'").fetchone()[0] == 0


def test_out_of_credit_backs_off(store):
    api = Apify(http=402)
    src = source(api, store)
    with pytest.raises(SourceSkipped, match="402"):
        src.fetch(SINCE)
    api.http = 201
    with pytest.raises(SourceSkipped, match="小时后再试"):
        src.fetch(SINCE)
    assert api.starts == []


def test_cadence(store):
    api = Apify([post(1)])
    src = source(api, store, groups=[{**GROUP, "every_hours": 24}])
    assert src.fetch(SINCE) and src.fetch(SINCE) == []
    assert len(api.starts) == 1
