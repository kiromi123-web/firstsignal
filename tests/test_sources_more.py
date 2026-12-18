"""Offline tests for huggingface / producthunt / appstore / v2ex / linuxdo / metaads."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from firstsignal.sources import REGISTRY, SourceSkipped

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(days=2)


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_v2ex_public_lists():
    topic = {"id": 1, "title": "Claude 绑卡失败怎么付款", "content": "求助", "url": "https://www.v2ex.com/t/1",
             "replies": 30, "created": int(NOW.timestamp()), "node": {"name": "claude"},
             "member": {"username": "u"}}
    src = REGISTRY["v2ex"]({}, client=client(lambda r: httpx.Response(200, json=[topic])), token="")
    items = src.fetch(SINCE)
    assert items and items[0].layer == "zh" and "绑卡" in items[0].title


def test_linuxdo_cloudflare_skips():
    html = "<html><title>Just a moment...</title></html>"
    src = REGISTRY["linuxdo"]({}, client=client(lambda r: httpx.Response(403, text=html)))
    with pytest.raises(SourceSkipped):
        src.fetch(SINCE)


def test_metaads_requires_token():
    with pytest.raises(SourceSkipped):
        REGISTRY["metaads"]({}, token="").fetch(SINCE)


def test_producthunt_feed_without_token():
    atom = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><id>tag:www.producthunt.com,2005:Post/42</id><title>Foo AI</title>
    <link rel="alternate" href="https://www.producthunt.com/posts/foo-ai"/>
    <published>{NOW.isoformat()}</published><content>Waitlist only</content>
    <author><name>maker</name></author></entry></feed>"""
    src = REGISTRY["producthunt"]({}, client=client(lambda r: httpx.Response(200, text=atom)), token="")
    items = src.fetch(SINCE)
    assert len(items) == 1 and items[0].title.startswith("Foo AI")


def test_appstore_falls_back_to_legacy_itunes():
    legacy = {"feed": {"entry": [
        {"im:name": {"label": "Chat AI Assistant"}, "id": {"label": "https://apps.apple.com/app/id9",
         "attributes": {"im:id": "9"}}, "im:artist": {"label": "Dev"},
         "category": {"attributes": {"label": "Productivity"}}},
        {"im:name": {"label": "Solitaire"}, "id": {"label": "x", "attributes": {"im:id": "10"}},
         "category": {"attributes": {"label": "Games"}}}]}}

    def handler(req):
        if "marketingtools" in req.url.host:
            raise httpx.ConnectTimeout("timeout", request=req)
        return httpx.Response(200, json=legacy)

    items = REGISTRY["appstore"]({"charts": ["top-free"]}, client=client(handler)).fetch(SINCE)
    assert [i.metrics["rank"] for i in items] == [1]
    assert "Chat AI Assistant" in items[0].title


def test_huggingface_models():
    models = [{"id": "org/cool-model", "likes": 500, "downloads": 9000, "trendingScore": 80,
               "createdAt": NOW.isoformat(), "pipeline_tag": "text-generation"}]
    src = REGISTRY["huggingface"]({"kinds": ["models"]},
                                  client=client(lambda r: httpx.Response(200, json=models)), token="")
    items = src.fetch(SINCE)
    assert items and items[0].url == "https://huggingface.co/org/cool-model"


def test_x_is_incremental_and_excludes_replies(tmp_path):
    from firstsignal.storage import Store
    store = Store(str(tmp_path / "x.db"))
    seen = []

    def handler(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200, json={"data": [], "includes": {"users": []}})

    src = REGISTRY["x"]({"user_ids": ["1"]}, client=client(handler), token="t", store=store)
    src.fetch(SINCE)
    src.fetch(SINCE)
    assert seen[0]["exclude"] == "retweets,replies"
    first, second = seen[0]["start_time"], seen[1]["start_time"]
    assert second > first  # second run only asks for posts since the previous run


def test_x_watchlist_file(tmp_path):
    wl = tmp_path / "wl.txt"
    wl.write_text("# header\n123  # @a\n456 # @b\nnot-an-id\n123\n", encoding="utf-8")
    src = REGISTRY["x"]({"user_ids": ["9"], "user_ids_file": str(wl)}, token="t")
    assert src.user_ids == ["9", "123", "456"]


def test_x_does_not_request_paid_user_expansions(tmp_path):
    wl = tmp_path / "wl.txt"
    wl.write_text("123  # @alice\n", encoding="utf-8")
    seen = []

    def handler(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200, json={"data": [{"id": "9", "text": "hi $10k MRR", "author_id": "123",
                                                    "created_at": NOW.isoformat()}]})

    items = REGISTRY["x"]({"user_ids_file": str(wl)}, client=client(handler), token="t").fetch(SINCE)
    assert "expansions" not in seen[0]
    assert items[0].url == "https://x.com/alice/status/9" and items[0].author == "alice"


def test_x_keyword_search_is_rate_limited_per_query(tmp_path):
    from firstsignal.storage import Store
    store = Store(str(tmp_path / "s.db"))
    paths = []

    def handler(req):
        paths.append(req.url.path)
        if req.url.path.endswith("/search/recent"):
            return httpx.Response(200, json={"data": [{"id": "77", "text": "GPT 6.3 中转 拼车", "author_id": "5",
                                                       "created_at": NOW.isoformat()}]})
        return httpx.Response(200, json={"data": []})

    src = REGISTRY["x"]({"searches": [{"q": "GPT 中转", "every_hours": 3, "max_results": 10, "name": "灰产需求"}]},
                        client=client(handler), token="t", store=store)
    items = src.fetch(SINCE)
    assert [i.external_id for i in items] == ["77"] and items[0].metrics["search"] == "灰产需求"
    src.fetch(SINCE)  # within 3h: search must not run again
    assert paths.count("/2/tweets/search/recent") == 1


def test_brave_search_filters_site_age_and_cadence(tmp_path):
    from firstsignal.storage import Store
    store, calls = Store(str(tmp_path / "b.db")), []

    def handler(req):
        calls.append(req.url.params["q"])
        assert req.headers["X-Subscription-Token"] == "k"
        return httpx.Response(200, json={"web": {"results": [
            {"url": "https://www.reddit.com/r/SideProject/comments/1/x", "title": "r/SideProject on Reddit: I hit $1k MRR",
             "description": "<strong>first</strong> customers", "age": "2 days ago"},
            {"url": "https://www.reddit.com/r/nfl/comments/2/y", "title": "r/nfl on Reddit: highlight", "age": "1 day ago"},
            {"url": "https://www.reddit.com/r/SideProject/comments/3/z", "title": "old", "page_age": "2024-01-01T00:00:00"}]}})

    src = REGISTRY["brave_search"]({"queries": [{"q": "site:reddit.com r/SideProject", "every_hours": 12,
                                                 "require": "reddit.com/r/sideproject"}]},
                                   client=client(handler), store=store, api_key="k")
    items = src.fetch(SINCE)
    assert [i.title for i in items] == ["I hit $1k MRR"] and items[0].text == "first customers"
    src.fetch(SINCE)
    assert len(calls) == 1  # cadence respected


def test_reddit_arctic_parses_filters_and_is_incremental(tmp_path):
    from firstsignal.storage import Store
    store, seen = Store(str(tmp_path / "r.db")), []
    ts = int(NOW.timestamp())

    def handler(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200, json={"data": [
            {"id": "a1", "title": "Hit $2k MRR with my AI invoice tool", "selftext": "first customers came from SEO",
             "created_utc": ts, "permalink": "/r/SaaS/comments/a1/x/", "subreddit": "SaaS", "score": 1,
             "num_comments": 0, "url": "https://myinvoice.ai"},
            {"id": "a2", "title": "hi", "selftext": "", "created_utc": ts, "permalink": "/r/SaaS/comments/a2/"},
            {"id": "a3", "title": "Removed post with a long enough title here", "selftext": "[removed]",
             "created_utc": ts, "removed_by_category": "moderator"}]})

    src = REGISTRY["reddit_arctic"]({"subreddits": ["SaaS"], "pause_seconds": 0}, client=client(handler), store=store)
    busy = {"n": 0}
    inner = handler

    def handler(req):  # noqa: F811 — first call: server busy (422), then succeed
        busy["n"] += 1
        return httpx.Response(422, json={"error": "Timeout. Maybe slow down a bit"}) if busy["n"] == 1 else inner(req)

    src.client = client(handler)
    items = src.fetch(SINCE)
    assert [i.external_id for i in items] == ["a1"]
    assert items[0].url == "https://www.reddit.com/r/SaaS/comments/a1/x/" and items[0].metrics["linked_url"] == "https://myinvoice.ai"
    src.fetch(SINCE)
    assert busy["n"] == 3 and seen[1]["after"] > seen[0]["after"]  # second run starts near the previous fetch, not 48h back


def test_telegram_channels_file_and_board(tmp_path):
    f = tmp_path / "tg.txt"
    f.write_text("goodch  # AI 新闻\nfinch stocks\n\n", encoding="utf-8")
    page = ('<div class="tgme_widget_message js-widget_message" data-post="{c}/7"><div class="tgme_widget_message_text js-message_text" dir="auto">'
            'Hit $5k MRR<br>details</div><span class="tgme_widget_message_views">1.2K</span>'
            '<time datetime="' + NOW.isoformat() + '" class="time">x</time></div>')

    def handler(req):
        c = req.url.path.split("/")[-1]
        return httpx.Response(200, text=page.replace("{c}", c)) if c != "deadch" else httpx.Response(500)

    src = REGISTRY["telegram"]({"channels_file": str(f), "channels": ["deadch"]}, client=client(handler))
    items = src.fetch(SINCE)
    assert [i.external_id for i in items] == ["goodch/7", "finch/7"]
    assert items[0].title == "Hit $5k MRR" and items[0].metrics["views"] == 1200
    assert "board" not in items[0].metrics and items[1].metrics["board"] == "stocks"


def test_youtube_rss_with_description(tmp_path):
    xml = ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">'
           '<entry><id>yt:video:abc</id><title>He made $2.8M with a tiny app</title><link rel="alternate" href="https://www.youtube.com/watch?v=abc"/>'
           f'<author><name>Starter Story</name></author><published>{NOW.isoformat()}</published>'
           '<media:group><media:description>Full breakdown of revenue</media:description>'
           '<media:community><media:statistics views="12345"/></media:community></media:group></entry></feed>')
    src = REGISTRY["youtube"]({"channel_ids": ["UCx"]}, client=client(lambda req: httpx.Response(200, text=xml)))
    it = src.fetch(SINCE)[0]
    assert it.text == "Full breakdown of revenue" and it.metrics["views"] == 12345 and it.author == "Starter Story"


def test_channel_sources_skip_without_list():
    from firstsignal.sources.base import SourceSkipped
    for n in ("telegram", "youtube"):
        try:
            REGISTRY[n]({}).fetch(SINCE)
            assert False
        except SourceSkipped:
            pass


def test_tg_title_skips_hashtag_lines():
    from firstsignal.sources.global_news import _TG_AD, _tg_title
    assert _tg_title("#News \n🌃 自留地晚报 【12.15】\n1️⃣ OpenAI 推出 Skydive") == "🌃 自留地晚报 【12.15】"
    assert _tg_title("#HiFi #Life\nSony 新耳机上市，售价 2999 元") == "Sony 新耳机上市，售价 2999 元"
    assert _TG_AD.search("#AD  #APP \n某某加速器") and not _TG_AD.search("#ADHD 研究")
