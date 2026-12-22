from datetime import datetime, timedelta, timezone

import httpx

from firstsignal import llm
from firstsignal.cards import emoji, make_card
from firstsignal.cluster import build_event
from firstsignal.lens import Lens
from firstsignal.models import RawItem

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def event():
    hn = RawItem(source="hackernews", layer="primary", external_id="1", url="https://news.ycombinator.com/item?id=1",
                 title="Waitlist only, US-only beta, $12k MRR, self-host with docker",
                 published_at=NOW - timedelta(hours=3), metrics={"points": 150, "num_comments": 40})
    gh = RawItem(source="github", layer="fact", external_id="acme/tool", url="https://github.com/acme/tool",
                 title="acme/tool", published_at=NOW - timedelta(hours=5), metrics={"stars": 500})
    return build_event("gh:acme/tool", [hn, gh])


def test_emoji_thresholds():
    assert (emoji(80), emoji(60), emoji(59.9)) == ("🟢", "🟡", "🔴")


def test_card_markdown_sections():
    ev = event()
    bd = Lens.load().score(ev, now=NOW)
    card = make_card(ev, bd, now=NOW)
    md = card.markdown
    assert md.startswith(emoji(bd.total) + " 情报卡 #" + ev.id)
    for s in ("首发：github", "UTC", "北京时间", "扩散：事实层", "中文圈 尚未出现", "### 证据",
              "https://news.ycombinator.com/item?id=1", "门槛类型：访问门槛", "### 打分明细",
              "| **合计** |", "### 下一步 3 件事 / 适配", "待 LLM 补充", "30 天复盘日：2027-01-13"):
        assert s in md, s
    assert card.review_due == NOW + timedelta(days=30)
    assert card.score == bd.total and card.lens == "barrier_gap"


def test_card_uses_llm_fields():
    ev = event()
    bd = Lens.load().score(ev, now=NOW)
    data = {"one_liner_zh": "一句话", "barrier_desc_zh": "需美国手机号",
            "bridge_ideas_zh": ["做中文镜像", "代部署", "写教程"], "risk_zh": "ToS"}
    md = make_card(ev, bd, llm=data, now=NOW).markdown
    assert "一句话：一句话" in md and "1. 做中文镜像" in md and "主要风险：ToS" in md


def test_llm_unconfigured_and_failure(monkeypatch):
    ev = event()
    bd = Lens.load().score(ev, now=NOW)
    for k in ("FS_LLM_BASE_URL", "FS_LLM_API_KEY", "FS_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    assert llm.enrich(ev, bd) is None
    monkeypatch.setenv("FS_LLM_BASE_URL", "https://llm.test/v1")
    monkeypatch.setenv("FS_LLM_API_KEY", "k")
    monkeypatch.setenv("FS_LLM_MODEL", "m")
    monkeypatch.setattr(llm, "RETRY_WAIT", 0)
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert llm.enrich(ev, bd, client=bad) is None
    content = '```json\n{"one_liner_zh":"a","barrier_desc_zh":"b","bridge_ideas_zh":"c","risk_zh":"d"}\n```'
    ok = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"choices": [{"message": {"content": content}}]})))
    got = llm.enrich(ev, bd, client=ok)
    assert {k: got[k] for k in ("one_liner_zh", "barrier_desc_zh", "bridge_ideas_zh", "risk_zh",
                                "opportunity_score", "barrier_type")} == {
        "one_liner_zh": "a", "barrier_desc_zh": "b", "bridge_ideas_zh": ["c"], "risk_zh": "d",
        "opportunity_score": None, "barrier_type": None}


def test_llm_triage_blends_score_and_anthropic_format(monkeypatch):
    ev = event()
    bd = Lens.load().score(ev, now=NOW)
    rule = bd.total
    monkeypatch.setenv("FS_LLM_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("FS_LLM_API_KEY", "k")
    monkeypatch.setenv("FS_LLM_MODEL", "m")
    monkeypatch.delenv("FS_LLM_FORMAT", raising=False)
    seen = {}
    body = ('{"opportunity_score": 90, "barrier_type": "访问门槛", "one_liner_zh": "a", '
            '"barrier_desc_zh": "b", "bridge_ideas_zh": ["c"], "risk_zh": "d"}')

    def handler(req):
        seen["url"], seen["key"] = str(req.url), req.headers.get("x-api-key")
        return httpx.Response(200, json={"content": [{"type": "text", "text": body}]})

    extra = llm.enrich(ev, bd, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert seen == {"url": "https://api.anthropic.com/v1/messages", "key": "k"}
    llm.blend(bd, extra)
    assert bd.total == round(min(100.0, 90 + llm.rule_nudge(rule)), 1)  # the verdict decides, rules nudge ±6
    assert bd.components["llm"] == 90.0 and bd.components["rule"] == round(rule, 1)
    assert bd.barrier_type == "访问门槛" and bd.reasons[0].startswith("LLM 研判")
