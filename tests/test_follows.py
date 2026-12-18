"""博主跟踪: parsing, resolving, incremental fetch, shared accounts, plan limits, analysis, API."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from firstsignal import follows as fl
from firstsignal.accounts import Accounts
from firstsignal.storage import Store

NOW = datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize("raw,plat,expect", [
    ("https://x.com/realDonaldTrump", None, ("x", "realdonaldtrump")),
    ("twitter.com/elonmusk/status/123", None, ("x", "elonmusk")),
    ("https://truthsocial.com/@realDonaldTrump", None, ("truth", "realdonaldtrump")),
    ("https://t.me/s/durov", None, ("telegram", "durov")),
    ("t.me/NewlearnerChannel/1234", None, ("telegram", "newlearnerchannel")),
    ("https://www.youtube.com/@MrBeast/videos", None, ("youtube", "@mrbeast")),
    ("https://youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA", None, ("youtube", "UCX6OQ3DkcsbYNE6H8uQQuVA")),
    ("@realDonaldTrump", "truth", ("truth", "realdonaldtrump")),
])
def test_parse_target(raw, plat, expect):
    assert fl.parse_target(raw, plat) == expect


@pytest.mark.parametrize("raw,plat", [("@someone", None), ("https://t.me/+AbCdEf", None), ("https://t.me/joinchat/xyz", None),
                                      ("https://youtu.be/abc", None), ("https://x.com/home", None), ("", "x")])
def test_parse_target_rejects(raw, plat):
    with pytest.raises(fl.FollowError):
        fl.parse_target(raw, plat)


def truth_handler(statuses):
    def h(req: httpx.Request):
        if req.url.path.endswith("/accounts/lookup"):
            return httpx.Response(200, json={"id": "107", "username": "realDonaldTrump", "display_name": "Donald J. Trump",
                                             "avatar_static": "https://a/t.png", "followers_count": 13_000_000,
                                             "note": "<p>45th &amp; 47th President</p>"})
        since = req.url.params.get("since_id")
        out = [s for s in statuses if not since or int(s["id"]) > int(since)]
        return httpx.Response(200, json=sorted(out, key=lambda s: -int(s["id"])))
    return h


def status(i, text, minutes_ago=5, reblog=None, media=0):
    return {"id": str(i), "created_at": iso(NOW - timedelta(minutes=minutes_ago)), "content": f"<p>{text}</p>",
            "url": f"https://truthsocial.com/@realDonaldTrump/{i}", "favourites_count": 10, "reblogs_count": 2,
            "replies_count": 1, "reblog": reblog, "media_attachments": [{"type": "image", "preview_url": "p"}] * media}


def fake_llm(calls):
    def fn(system, user):
        calls.append(user)
        ids = [line.split("]")[0][4:] for line in user.split("\n") if line.startswith("[id=")]
        return json.dumps({"items": [{"id": i, "summary_zh": f"摘要{i}，建议买入", "importance": 80, "category": "经济贸易",
                                      "why_zh": "影响进口商", "affected": [{"name": "英伟达", "type": "公司", "ticker": "NVDA"}]}
                                     for i in ids]}, ensure_ascii=False)
    return fn


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "f.db")
    yield st
    st.close()


def user(store, email="u@x.co", plan="free"):
    acc = Accounts(store)
    u = acc.create_user(email, "pass-word-1", plan=plan) if hasattr(acc, "create_user") else None
    return u


def test_truth_follow_fetch_incremental_and_analysis(store):
    statuses = [status(1, "Tariffs on chips start Monday"), status(2, "", media=1), status(3, "RT", reblog=status(9, "Great rally"))]
    client = httpx.Client(transport=httpx.MockTransport(truth_handler(statuses)))
    f = fl.Follows(store)
    acc = f.add(None, "https://truthsocial.com/@realDonaldTrump", client=client)
    assert acc["display_name"] == "Donald J. Trump" and acc["bio"] == "45th & 47th President"
    calls = []
    assert f.refresh(f.account(acc["id"]), client, fake_llm(calls)) == 3
    posts = f.posts(None)
    assert [p["post_id"] for p in posts][0] in {"1", "2", "3"} and len(posts) == 3
    by = {p["post_id"]: p for p in posts}
    assert by["2"]["text"] == "[仅图片]" and by["3"]["kind"] == "repost" and "Great rally" in by["3"]["text"]
    a = by["1"]["analysis"]
    assert a["importance"] == 80 and a["affected"][0]["ticker"] == "NVDA" and "建议买入" not in a["summary_zh"]
    # second round: only the new post is fetched and analysed
    statuses.append(status(4, "New executive order", minutes_ago=1))
    calls.clear()
    assert f.refresh(f.account(acc["id"]), client, fake_llm(calls)) == 1
    assert len(calls) == 1 and "[id=4]" in calls[0] and "[id=1]" not in calls[0]
    assert f.posts(None, min_importance=90) == []


def test_shared_account_and_unfollow_cleanup(store):
    client = httpx.Client(transport=httpx.MockTransport(truth_handler([status(1, "hi")])))
    f = fl.Follows(store)
    acc = Accounts(store)
    u1 = {"id": 11, "role": "user", "plan": "free"}
    u2 = {"id": 12, "role": "user", "plan": "free"}
    a1 = f.add(u1, "@realDonaldTrump", "truth", client=client)
    a2 = f.add(u2, "truthsocial.com/@realdonaldtrump", client=client)
    assert a1["id"] == a2["id"]  # one shared account
    f.refresh(f.account(a1["id"]), client, fake_llm([]))
    assert len(f.posts(u1)) == 1 and len(f.posts(u2)) == 1 and f.posts({"id": 99}) == []
    f.remove(u1, a1["id"])
    assert f.account(a1["id"]) is not None and f.posts(u1) == []
    f.remove(u2, a1["id"])
    assert f.account(a1["id"]) is None
    assert store.conn.execute("SELECT COUNT(*) FROM follow_posts").fetchone()[0] == 0
    with pytest.raises(fl.FollowError):
        f.add(u1, "@realDonaldTrump", "truth", client=client) and f.add(u1, "@realDonaldTrump", "truth", client=client)
    assert acc  # silence


def test_x_budget_and_fetch(store, monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "t")
    monkeypatch.setenv("FS_FOLLOW_X_DAILY", "3")
    seen = []

    def h(req):
        seen.append(dict(req.url.params))
        if "/users/by/username/" in req.url.path:
            return httpx.Response(200, json={"data": {"id": "25073877", "name": "Donald J. Trump", "public_metrics": {"followers_count": 1}}})
        return httpx.Response(200, json={"data": [
            {"id": "5", "text": "hello", "created_at": iso(NOW), "public_metrics": {"like_count": 3, "impression_count": 100}},
            {"id": "4", "text": "older", "created_at": iso(NOW - timedelta(hours=1))}]})
    client = httpx.Client(transport=httpx.MockTransport(h))
    f = fl.Follows(store)
    acc = f.add(None, "https://x.com/realDonaldTrump", client=client)
    assert f.refresh(f.account(acc["id"]), client, fake_llm([])) == 2
    assert seen[-1]["exclude"] == "replies,retweets" and "since_id" not in seen[-1]
    assert f.x_budget_left() == 1 and f.account(acc["id"])["cursor"] == "5"
    f.refresh(f.account(acc["id"]), client, fake_llm([]))
    assert seen[-1]["since_id"] == "5"
    assert f.x_budget_left() == 0
    assert f.refresh(f.account(acc["id"]), client, fake_llm([])) == 0
    assert "额度已用完" in f.account(acc["id"])["last_status"]


TG_PAGE = """<div class="tgme_channel_info"></div>
<div class="tgme_widget_message js-widget_message" data-post="durov/401"><div class="tgme_widget_message_text js-message_text" dir="auto">Old post here</div>
<span class="tgme_widget_message_views">1.2K</span><time datetime="2026-12-14T10:00:00+00:00" class="time">10:00</time></a></div>
<div class="tgme_widget_message js-widget_message" data-post="durov/402"><div class="tgme_widget_message_text js-message_text" dir="auto">New <b>Telegram</b> feature</div>
<span class="tgme_widget_message_views">3M</span><time datetime="2026-12-15T10:00:00+00:00" class="time">10:00</time></a></div>"""


def test_telegram_channel_and_group_rejected(store):
    def h(req):
        if req.url.path == "/s/somegroup":
            return httpx.Response(302, headers={"location": "https://t.me/somegroup"})
        return httpx.Response(200, text='<meta property="og:title" content="Pavel Durov">' + TG_PAGE)
    client = httpx.Client(transport=httpx.MockTransport(h))
    f = fl.Follows(store)
    with pytest.raises(fl.FollowError, match="公开频道"):
        f.add(None, "https://t.me/somegroup", client=client)
    acc = f.add(None, "https://t.me/durov", client=client)
    assert acc["display_name"] == "Pavel Durov"
    assert f.refresh(f.account(acc["id"]), client, fake_llm([])) == 2
    store.conn.execute("UPDATE follow_accounts SET cursor='401' WHERE id=?", (acc["id"],))
    posts, cur = fl.fetch_posts(f.account(acc["id"]), client)
    assert [p["post_id"] for p in posts] == ["402"] and posts[0]["metrics"]["views"] == 3_000_000 and cur == "402"


def test_youtube_resolve_handle(store):
    feed = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"><title>MrBeast</title>
      <entry><id>yt:video:abc</id><yt:videoId>abc</yt:videoId><title>I Built A City</title><published>{iso(NOW)}</published>
      <media:group><media:description>desc</media:description><media:community><media:statistics views="12345"/></media:community></media:group></entry></feed>"""

    def h(req):
        if req.url.path == "/@mrbeast":
            return httpx.Response(200, text='<link rel="canonical" href="https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA">'
                                             '<meta property="og:title" content="MrBeast">')
        return httpx.Response(200, text=feed)
    client = httpx.Client(transport=httpx.MockTransport(h))
    f = fl.Follows(store)
    acc = f.add(None, "https://www.youtube.com/@MrBeast", client=client)
    assert acc["platform_id"] == "UCX6OQ3DkcsbYNE6H8uQQuVA"
    assert f.refresh(f.account(acc["id"]), client, fake_llm([])) == 1
    p = f.posts(None)[0]
    assert p["kind"] == "video" and p["metrics"]["views"] == 12345 and p["text"].startswith("I Built A City")


def test_due_respects_cadence(store):
    f = fl.Follows(store)
    store.conn.execute("INSERT INTO follow_accounts (platform, handle, platform_id, created_at, last_fetch_at) VALUES ('youtube','@a','UC1','x',?)",
                       (NOW.isoformat(),))
    store.conn.execute("INSERT INTO follow_accounts (platform, handle, platform_id, created_at) VALUES ('truth','b','2','x')")
    store.conn.execute("INSERT INTO follow_accounts (platform, handle, platform_id, created_at) VALUES ('truth','orphan','3','x')")
    store.conn.executemany("INSERT INTO user_follows VALUES (1, ?, 'x')", [(1,), (2,)])
    store.conn.commit()
    assert [a["handle"] for a in f.due()] == ["b"]  # youtube fetched just now; orphan has no followers


