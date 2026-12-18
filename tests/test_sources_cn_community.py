"""Offline tests for 知乎 (hot list / columns) and linux.do RSS, incl. anti-bot cooldowns."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from firstsignal.sources import REGISTRY, SourceSkipped
from firstsignal.sources._http import cooldown_left
from firstsignal.storage import Store

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(days=2)


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "t.db")


LINUXDO_RSS = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>LINUX DO</title>
<item><title>菲区chatgpt pro 200攻略</title><dc:creator><![CDATA[ninja0]]></dc:creator><category>福利羊毛</category>
<description><![CDATA[<p>1.菲区chatgpt号官网绑卡<br>2.菲区ios充</p><p><small>37 个帖子 - 21 位参与者</small></p>
<p><a href="https://linux.do/t/topic/3367579">阅读完整话题</a></p>]]></description>
<link>https://linux.do/t/topic/3367579</link><pubDate>{format_datetime(NOW)}</pubDate>
<guid isPermaLink="false">linux.do-topic-3367579</guid></item>
<item><title>老帖</title><category>搞七捻三</category><description>x</description>
<link>https://linux.do/t/topic/1</link><pubDate>{format_datetime(NOW - timedelta(days=9))}</pubDate></item>
</channel></rss>"""


def test_linuxdo_rss_parses_counts_and_category():
    src = REGISTRY["linuxdo"]({"paths": ["/latest.rss"]}, client=client(lambda r: httpx.Response(200, text=LINUXDO_RSS)))
    items = src.fetch(SINCE)
    assert [i.external_id for i in items] == ["3367579"]  # old topic dropped on latest
    it = items[0]
    assert it.metrics["posts_count"] == 37 and it.metrics["participants"] == 21 and it.metrics["category"] == "福利羊毛"
    assert it.author == "ninja0" and "绑卡" in it.text and "阅读完整话题" not in it.text


def test_linuxdo_daily_top_keeps_older_hot_topics():
    src = REGISTRY["linuxdo"]({"paths": ["/top.rss?period=daily"]},
                              client=client(lambda r: httpx.Response(200, text=LINUXDO_RSS)))
    items = src.fetch(SINCE)
    assert len(items) == 2 and items[0].metrics["daily_top_rank"] == 1


def test_linuxdo_challenge_sets_cooldown(store):
    html = "<!DOCTYPE html><html><title>Just a moment...</title></html>"
    calls = []
    src = REGISTRY["linuxdo"]({}, client=client(lambda r: calls.append(1) or httpx.Response(429, text=html)), store=store)
    with pytest.raises(SourceSkipped):
        src.fetch(SINCE)
    assert cooldown_left(store, "cooldown:linuxdo") > 2 * 3600
    with pytest.raises(SourceSkipped):
        src.fetch(SINCE)
    assert len(calls) == 1  # second run never touched the network


HOT = {"data": [
    {"type": "hot_list_feed", "detail_text": "1234 万热度",
     "target": {"id": 111, "type": "question", "title": "如何看待 GPT-6.3 Astra 国内无法使用？",
                "url": "https://api.zhihu.com/questions/111", "excerpt": "摘要", "answer_count": 300,
                "follower_count": 9000, "created": int(NOW.timestamp())}},
    {"type": "hot_list_feed", "detail_text": "56 万热度",
     "target": {"id": 222, "type": "article", "title": "一篇文章", "url": "https://api.zhihu.com/articles/222"}},
]}


def test_zhihu_hot_parses_and_respects_cadence(store):
    calls = []
    src = REGISTRY["zhihu_hot"]({}, client=client(lambda r: calls.append(1) or httpx.Response(200, json=HOT)), store=store)
    items = src.fetch(SINCE)
    assert [i.url for i in items] == ["https://www.zhihu.com/question/111", "https://zhuanlan.zhihu.com/p/222"]
    assert items[0].metrics["hot"] == 1234e4 and items[0].metrics["answers"] == 300 and items[0].metrics["rank"] == 1
    assert src.fetch(SINCE) == [] and len(calls) == 1  # every 2h


def test_zhihu_unhuman_triggers_cooldown(store):
    body = {"error": {"need_login": True, "redirect": "https://www.zhihu.com/account/unhuman?type=S6E3V1"}}
    src = REGISTRY["zhihu_hot"]({}, client=client(lambda r: httpx.Response(403, json=body)), store=store)
    with pytest.raises(SourceSkipped):
        src.fetch(SINCE)
    assert cooldown_left(store, "cooldown:zhihu") > 5 * 3600
    cols = REGISTRY["zhihu_columns"]({"columns": ["hemingke"]}, client=client(lambda r: pytest.fail("no call")),
                                     store=store)
    with pytest.raises(SourceSkipped):  # cooldown is shared across 知乎 sources
        cols.fetch(SINCE)


def test_zhihu_columns(store):
    arts = {"data": [{"id": 9, "title": "我用 AI 做了个小工具，月入 3 万", "url": "https://zhuanlan.zhihu.com/p/9",
                      "created": int(NOW.timestamp()), "excerpt": "<b>复盘</b>", "voteup_count": 88,
                      "comment_count": 5, "author": {"name": "某人"}},
                     {"id": 8, "title": "old", "created": int((NOW - timedelta(days=30)).timestamp())}]}
    src = REGISTRY["zhihu_columns"]({"columns": [{"name": "hemingke", "board": "tech"}], "pause_seconds": 0},
                                    client=client(lambda r: httpx.Response(200, json=arts)), store=store)
    items = src.fetch(SINCE)
    assert len(items) == 1 and items[0].text == "复盘" and items[0].metrics["likes"] == 88
    assert items[0].metrics["board"] == "tech" and items[0].external_id == "zhihu_p:9"


def test_zhihu_columns_requires_list():
    with pytest.raises(SourceSkipped):
        REGISTRY["zhihu_columns"]({}).fetch(SINCE)
