import json
from datetime import datetime, timezone

import httpx

from firstsignal import llm
from firstsignal.cluster import cluster
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem, ScoreBreakdown
from firstsignal.storage import Store

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def _ev(i, title, source="github"):
    return cluster([RawItem(source=source, layer="primary", external_id=str(i), url=f"https://e.test/{i}",
                            title=title, text="", published_at=NOW, fetched_at=NOW, metrics={})])[0]


def test_translate_and_store(tmp_path, monkeypatch):
    for k, v in {"FS_LLM_BASE_URL": "https://llm.test/v1", "FS_LLM_API_KEY": "k", "FS_LLM_MODEL": "m",
                 "FS_LLM_FORMAT": "anthropic"}.items():
        monkeypatch.setenv(k, v)
    es = EventStore(Store(str(tmp_path / "t.db")))
    en, zh, judged = _ev(1, "sahenjp/RustXNG: Self-hosted metasearch for AI agents"), _ev(2, "不降智 GPT 中转", "v2ex"), _ev(3, "Judged thing")
    es.save_events([(e, ScoreBreakdown(total=s)) for e, s in ((en, 40), (zh, 30), (judged, 50))], "barrier_gap", NOW)
    es.set_llm(judged.id, {"headline_zh": "已研判"})
    todo = es.missing_zh_titles()
    assert [t[0] for t in todo] == [en.id]  # Chinese titles and judged events are skipped

    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text":
                              '{"1": ["RustXNG：给 AI Agent 用的自托管元搜索引擎", "Rust 写的 SearXNG 替代"]}'}]})

    out = llm.translate_titles(todo, client=httpx.Client(transport=httpx.MockTransport(handler)))
    es.set_zh_titles(out)
    ev = es.get_event(en.id)
    assert ev["title_zh"].startswith("RustXNG：") and ev["gist_zh"]
    assert "中文" in seen[0]["system"] and es.missing_zh_titles() == []
    assert es.list_events(q="元搜索")[0]["id"] == en.id

    # title changed (event grew a better first item) → translation is stale, re-queued
    es.conn.execute("UPDATE events SET title='sahenjp/RustXNG v2' WHERE id=?", (en.id,))
    assert es.get_event(en.id)["title_zh"] is None and es.missing_zh_titles()[0][0] == en.id
