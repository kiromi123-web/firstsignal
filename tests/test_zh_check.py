from datetime import datetime, timezone

import httpx

from firstsignal import llm, zh_check
from firstsignal.cards import render_markdown
from firstsignal.cluster import cluster
from firstsignal.lens import Lens
from firstsignal.models import RawItem

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def _client(total):
    def handler(req):
        assert req.url.params.get("operator") == "and" and '"' not in req.url.params.get("q")
        order = req.url.params.get("order")
        created = "2026-12-01T08:00:00" if order == "1" else "2026-12-13T08:00:00"
        hits = [{"_source": {"id": 42, "title": "OpenClaw 代部署", "created": created}}] if total else []
        return httpx.Response(200, json={"total": total, "hits": hits})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_check_picks_strongest_term_and_dates():
    res = zh_check.check(["OpenClaw", "龙虾"], client=_client(37))
    assert res["total"] == 37 and res["first_seen"].startswith("2026-12-01")
    assert res["examples"][0]["url"] == "https://www.v2ex.com/t/42"
    assert "37 条" in zh_check.describe(res, NOW)


def test_check_zero_and_failure():
    assert "尚未出现" in zh_check.describe(zh_check.check(["NewThing"], client=_client(0)), NOW)
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert zh_check.check(["x"], client=bad) is None


def test_infer_barrier_from_description():
    assert llm.infer_barrier("海外工具需要境外支付（信用卡）") == "支付门槛"
    assert llm.infer_barrier("需要自己部署 Docker") == "操作门槛"
    assert llm.infer_barrier("无跨境门槛，国内可直接用") is None


def test_card_uses_chinese_headline_and_flags_unverified():
    it = RawItem(source="x", layer="primary", external_id="1", url="https://x.com/a/status/1",
                 title="I think we are overcomplicating things.", text="$400k", published_at=NOW,
                 fetched_at=NOW, metrics={})
    ev = cluster([it])[0]
    bd = Lens.load().score(ev, now=NOW)
    md = render_markdown(ev, bd, {"headline_zh": "AI 圣诞电影生成器自称月入 40 万美元",
                                  "claim_status": "自述未核实", "one_liner_zh": "x",
                                  "xianyu_keywords_zh": ["AI 圣诞视频 代做"],
                                  "zh_check": {"total": 0, "term": "Christmas movie AI"}}, now=NOW)
    assert "## AI 圣诞电影生成器自称月入 40 万美元" in md
    assert "未核实" in md and "原文：I think we are" in md
    assert "闲鱼人工抽检" in md and "0 条" in md
