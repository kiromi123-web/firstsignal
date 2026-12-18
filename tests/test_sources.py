from datetime import datetime, timezone

import httpx
import pytest

from firstsignal.sources import REGISTRY, SourceSkipped
from firstsignal.sources.github import GitHubSource, snapshot_stars
from firstsignal.sources.hackernews import HackerNewsSource
from firstsignal.sources.reddit import RedditSource
from firstsignal.sources.rss import RSSSource
from firstsignal.sources.x import XSource
from firstsignal.storage import Store

SINCE = datetime(2026, 12, 1, tzinfo=timezone.utc)
TS = int(datetime(2026, 12, 10, tzinfo=timezone.utc).timestamp())


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), timeout=5)


def test_registry_has_all_sources():
    assert {"hackernews", "github", "reddit", "rss", "x", "policy_watch"} <= set(REGISTRY)


def test_hackernews_parses_and_dedupes():
    calls = []

    def handler(req: httpx.Request):
        calls.append(dict(req.url.params))
        hit = {"objectID": "42", "title": "Show HN: Foo", "url": "https://foo.dev", "author": "pg",
               "points": 120, "num_comments": 33, "created_at_i": TS}
        return httpx.Response(200, json={"hits": [hit]})

    items = HackerNewsSource(client=client(handler)).fetch(SINCE)
    assert len(calls) == 2
    assert calls[0]["tags"] == "(story,show_hn)"
    assert calls[0]["numericFilters"] == f"created_at_i>{int(SINCE.timestamp())}"
    assert "query" in calls[1]
    assert len(items) == 1
    it = items[0]
    assert it.layer == "primary" and it.url == "https://news.ycombinator.com/item?id=42"
    assert it.metrics == {"points": 120, "num_comments": 33, "linked_url": "https://foo.dev", "hn_id": "42"}


def test_github_parses_and_snapshots():
    seen = {}

    def handler(req: httpx.Request):
        seen["q"] = req.url.params["q"]
        seen["auth"] = req.headers.get("authorization")
        repo = {"full_name": "Acme/Tool", "html_url": "https://github.com/Acme/Tool",
                "description": "一个工具 tool", "stargazers_count": 300, "forks_count": 12,
                "language": "Python", "created_at": "2026-12-09T00:00:00Z", "owner": {"login": "Acme"}}
        return httpx.Response(200, json={"items": [repo]})

    items = GitHubSource(client=client(handler), token="t0k").fetch(SINCE)
    assert seen["q"] == "created:>2026-12-01 stars:>20"
    assert seen["auth"] == "Bearer t0k"
    m = items[0].metrics
    assert items[0].layer == "fact"
    assert (m["stars"], m["forks"], m["language"], m["has_zh_readme"]) == (300, 12, "Python", True)
    store = Store()
    snapshot_stars(store, items)
    row = store.conn.execute("SELECT key, value FROM metric_snapshots").fetchone()
    assert (row["key"], row["value"]) == ("gh:acme/tool", 300)


def test_reddit_skips_without_creds(monkeypatch):
    for k in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USER_AGENT"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SourceSkipped):
        RedditSource().fetch(SINCE)


def test_reddit_oauth_and_parse():
    def handler(req: httpx.Request):
        if req.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "abc"})
        assert req.headers["authorization"] == "bearer abc"
        posts = [{"data": {"name": "t3_1", "title": "Is there a tool for X?", "selftext": "pls",
                           "permalink": "/r/SaaS/comments/1/x/", "created_utc": TS, "score": 50,
                           "num_comments": 4, "subreddit": "SaaS", "is_self": True}},
                 {"data": {"name": "t3_0", "title": "old", "created_utc": 0}}]
        return httpx.Response(200, json={"data": {"children": posts}})

    cfg = {"subreddits": ["SaaS"], "client_id": "id", "client_secret": "s", "user_agent": "ua"}
    items = RedditSource(cfg, client=client(handler)).fetch(SINCE)
    assert [i.external_id for i in items] == ["t3_1"]
    assert items[0].layer == "primary" and items[0].metrics["score"] == 50


RSS = """<rss><channel><item><title>Post A</title><link>https://a.dev/1</link>
<guid>a1</guid><pubDate>Thu, 10 Dec 2026 08:00:00 GMT</pubDate><description>hi</description></item>
<item><title>Old</title><link>https://a.dev/0</link><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>tag:b,1</id><title>Entry B</title>
<link rel="alternate" href="https://b.dev/1"/><updated>2026-12-10T09:00:00Z</updated>
<author><name>bob</name></author><summary>sum</summary></entry></feed>"""


def test_rss_and_atom():
    def handler(req: httpx.Request):
        return httpx.Response(200, text=RSS if "rss" in str(req.url) else ATOM)

    cfg = {"feeds": ["https://x.test/rss", "https://x.test/atom"], "layer": "hype", "name": "blogs"}
    items = RSSSource(cfg, client=client(handler)).fetch(SINCE)
    assert [(i.title, i.url) for i in items] == [("Post A", "https://a.dev/1"), ("Entry B", "https://b.dev/1")]
    assert all(i.layer == "hype" and i.source == "blogs" for i in items)
    assert items[1].author == "bob"


def test_x_skips_without_token(monkeypatch):
    monkeypatch.delenv("X_BEARER_TOKEN", raising=False)
    with pytest.raises(SourceSkipped):
        XSource({"user_ids": ["1"]}).fetch(SINCE)


def test_x_parses():
    def handler(req: httpx.Request):
        assert req.url.path == "/2/users/99/tweets"
        assert req.headers["authorization"] == "Bearer tk"
        return httpx.Response(200, json={
            "data": [{"id": "555", "text": "We hit $10k MRR\nmore", "author_id": "99",
                      "created_at": "2026-12-10T10:00:00.000Z",
                      "public_metrics": {"like_count": 7, "retweet_count": 2, "reply_count": 1},
                      "entities": {"urls": [{"expanded_url": "https://prod.dev"}]}}],
            "includes": {"users": [{"id": "99", "username": "maker"}]}})

    items = XSource({"user_ids": ["99"]}, client=client(handler), token="tk").fetch(SINCE)
    it = items[0]
    assert it.url == "https://x.com/maker/status/555" and it.title == "We hit $10k MRR"
    assert it.metrics["likes"] == 7 and it.metrics["linked_url"] == "https://prod.dev"
