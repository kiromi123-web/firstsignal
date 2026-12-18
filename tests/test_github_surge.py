import base64
from datetime import datetime, timedelta, timezone

import httpx

from firstsignal.sources import REGISTRY
from firstsignal.sources.github import zh_ratio
from firstsignal.storage import Store

NOW = datetime.now(timezone.utc)


def repo(name, stars, created):
    return {"full_name": name, "html_url": f"https://github.com/{name}", "description": "self-hosted agent",
            "stargazers_count": stars, "forks_count": 1, "created_at": created.isoformat(),
            "owner": {"login": name.split("/")[0]}}


def test_zh_ratio():
    assert zh_ratio("这是一个中文说明文档，用于一键部署") > 0.5
    assert zh_ratio("This is an English README for a tool") < 0.1


def test_surge_and_readme(tmp_path):
    store = Store(str(tmp_path / "g.db"))
    old = NOW - timedelta(days=6)
    # a repo seen in an earlier run, 300 stars ~20h ago
    seed = REGISTRY["github"]({}, token="")._to_item(repo("acme/agent", 300, old))
    store.upsert_items([seed])
    store.add_snapshot("gh:acme/agent", "stars", 300, NOW - timedelta(hours=20))

    readme = base64.b64encode("# 中文说明\n一键部署，国内可用".encode()).decode()

    def handler(req):
        p = req.url.path
        if p.startswith("/search/"):
            return httpx.Response(200, json={"items": [repo("new/tool", 80, NOW - timedelta(hours=5))]})
        if p.endswith("/readme"):
            return httpx.Response(200, json={"content": readme})
        if p == "/repos/acme/agent":
            return httpx.Response(200, json=repo("acme/agent", 700, old))  # +400 in 20h
        return httpx.Response(404)

    src = REGISTRY["github"]({}, client=httpx.Client(transport=httpx.MockTransport(handler)), token="t", store=store)
    items = {i.external_id: i for i in src.fetch(NOW - timedelta(days=2))}
    assert items["new/tool"].metrics["has_zh_readme"] is True
    surge = [i for i in items.values() if i.metrics.get("surge")]
    assert len(surge) == 1 and surge[0].metrics["stars_per_day_24h"] > 400
    assert surge[0].url == "https://github.com/acme/agent" and "涨星加速" in surge[0].title
    # README result is cached: second fetch makes no README call
    calls = []
    src2 = REGISTRY["github"]({}, client=httpx.Client(transport=httpx.MockTransport(
        lambda r: (calls.append(r.url.path), handler(r))[1])), token="t", store=store)
    src2.fetch(NOW - timedelta(days=2))
    assert not any(c.endswith("/readme") for c in calls)


def test_no_extra_calls_without_token(tmp_path):
    store = Store(str(tmp_path / "g.db"))
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={"items": []})

    REGISTRY["github"]({}, client=httpx.Client(transport=httpx.MockTransport(handler)), token="", store=store).fetch(NOW)
    assert calls == ["/search/repositories"]
