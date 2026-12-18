import logging
from datetime import datetime, timedelta, timezone

import httpx

from firstsignal.models import Card, ScoreBreakdown
from firstsignal.sinks import FeishuSink, MarkdownDirSink, TelegramSink, WebhookSink, build_sinks, slugify

NOW = datetime(2026, 12, 14, 20, tzinfo=timezone.utc)  # 2026-12-15 in Beijing
ENV = ["FS_TG_BOT_TOKEN", "FS_TG_CHAT_ID", "FS_FEISHU_WEBHOOK", "FS_WEBHOOK_URL"]


def card(score=72.4):
    return Card(event_id="abc123", lens="barrier_gap", score=score, breakdown=ScoreBreakdown(total=score),
                markdown="# card\nbody\n", created_at=NOW, review_due=NOW + timedelta(days=30))


def test_missing_env_skips_with_log(monkeypatch, caplog):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FS_TG_BOT_TOKEN", "t")  # chat id still missing
    with caplog.at_level(logging.INFO, logger="firstsignal.sinks"):
        sinks = build_sinks(["stdout", "telegram", "feishu", "webhook", "nope"])
    assert [s.name for s in sinks] == ["stdout"]
    text = caplog.text
    assert "telegram: skipped (missing env FS_TG_CHAT_ID)" in text
    assert "feishu: skipped" in text and "webhook: skipped" in text and "nope: unknown" in text


def test_markdown_dir_sink(tmp_path):
    sink = build_sinks([{"name": "markdown", "dir": str(tmp_path)}])[0]
    assert isinstance(sink, MarkdownDirSink)
    sink.send(card(), "Show HN: Foo — $12k MRR!")
    path = tmp_path / "2026-12-15" / "072-show-hn-foo-12k-mrr.md"
    assert path.read_text(encoding="utf-8") == "# card\nbody\n"
    assert slugify("中文 标题!!") == "中文-标题"


def test_http_sinks_post_payloads(monkeypatch):
    for k, v in zip(ENV, ["tok", "42", "https://feishu.test/hook", "https://hook.test/in"]):
        monkeypatch.setenv(k, v)
    seen = []

    def handler(req):
        seen.append((str(req.url), req.read().decode()))
        return httpx.Response(500 if "hook.test" in str(req.url) else 200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert TelegramSink(client=client).send(card(), "t")
    assert FeishuSink(client=client).send(card(), "t")
    assert not WebhookSink(client=client).send(card(), "t")  # HTTP 500 → False, no raise
    assert seen[0][0] == "https://api.telegram.org/bottok/sendMessage" and '"chat_id":"42"' in seen[0][1]
    assert '"msg_type":"text"' in seen[1][1]
    assert '"barrier_type"' in seen[2][1]
