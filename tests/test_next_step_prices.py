"""「下一步」 carries no amount of money the material does not contain (llm.price_free, scripts/scrub_next_steps)."""

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from firstsignal import llm
from firstsignal.cluster import build_event
from firstsignal.lens import Lens
from firstsignal.models import RawItem
from firstsignal.storage import Store

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
TAIL = "整理这篇帖子的完整操作路径，翻译成中文教程发布在小红书或知识星球，测试付费意愿，定价 99-199 元。"
MID = "在闲鱼或微信群开「迁移代办」服务，帮独立开发者完成账号注册、历史订单导出，定价 500-2000 元/次，先接 3-5 单验证需求。"
TAIL_CUT = "整理这篇帖子的完整操作路径，翻译成中文教程发布在小红书或知识星球，测试付费意愿。"
MID_CUT = "在闲鱼或微信群开「迁移代办」服务，帮独立开发者完成账号注册、历史订单导出，先接 3-5 单验证需求。"

# Sentences as the judge wrote them in production (2026-12-18, shortened), and what must be left of each.
# Only words that mean nothing without the number go with it; 「收费」「服务费」「卖」 stay.
REAL = [
    (TAIL, TAIL_CUT),
    (MID, MID_CUT),
    ("做一个中文版最小原型，先在闲鱼/微信以199-499元/年的价格测试付费转化", "做一个中文版最小原型，先在闲鱼/微信测试付费转化"),
    ("手动跑报告再翻译成中文交付，验证国内用户是否愿意付费，定价 99-299 元/次测试转化。", "手动跑报告再翻译成中文交付，验证国内用户是否愿意付费，测试转化。"),
    ("帮商家把邮件配置好，收一次性服务费 500-1500 元，同时积累对这个场景的理解。", "帮商家把邮件配置好，收一次性服务费，同时积累对这个场景的理解。"),
    ("整理成付费模板包，在爱发电或 Gumroad 定价 29-49 元，测试小额付费意愿。", "整理成付费模板包，在爱发电或 Gumroad，测试小额付费意愿。"),
    ("附带百度网盘一键安装包，收 9.9 元打赏或知识星球会员。", "附带百度网盘一键安装包，收打赏或知识星球会员。"),
    ("搭建中文版 AI 职业头像工具，定价 9.9-29 元人民币，先在小红书发测评帖", "搭建中文版 AI 职业头像工具，先在小红书发测评帖"),
    ("打包成一键安装包，在闲鱼或爱发电上卖 9.9-29.9 元", "打包成一键安装包，在闲鱼或爱发电上卖"),
    ("协助完成税务设置，按项目收费（参考市场定价 500–2000 元/次），在闲鱼和即刻获客。", "协助完成税务设置，按项目收费，在闲鱼和即刻获客。"),
    ("提供个性化催款邮件模板，定价低于 $50/月，主打中小跨境卖家；", "提供个性化催款邮件模板，主打中小跨境卖家"),
    ("在闲鱼/爱发电上以「DeepSeek 电脑助手」名义收费 9-29 元，先验证付费意愿", "在闲鱼/爱发电上以「DeepSeek 电脑助手」名义收费，先验证付费意愿"),
    ("提供「远程帮装」服务，收取 50-100 元/次的代配置费，测试真实付费需求。", "提供「远程帮装」服务，收取代配置费，测试真实付费需求。"),
    ("先做成付费教程或代做服务验证需求，月收费 500-2000 元区间测试转化。", "先做成付费教程或代做服务验证需求，测试转化。"),
    ("用真实数据验证国内用户是否愿意付费（哪怕先收 9.9 元/月）。", "用真实数据验证国内用户是否愿意付费。"),
    ("你用合规API出原型+代码，按项目收费（500-2000元/个）", "你用合规API出原型+代码，按项目收费"),
    ("引流到付费一对一代部署服务，按台收费 200-500 元", "引流到付费一对一代部署服务，按台收费"),
    ("发布在独立站卖家社群/知识星球，收费 99-299 元；", "发布在独立站卖家社群/知识星球"),
    ("在闲鱼/微信私域承接外包，单集定价500-2000元", "在闲鱼/微信私域承接外包"),
    ("若缺失可作为插件切入，重点服务月销 5 万元以上的中小卖家。", "若缺失可作为插件切入，重点服务中小卖家。"),
    ("用国内电价（约 0.6 元/度）、国内云 GPU 价格（AutoDL/阿里云）重新建模", "用国内电价、国内云 GPU 价格（AutoDL/阿里云）重新建模"),
    ("跑通核心流程后再考虑会员订阅（如年费 30-68 元）或与保险平台合作导流变现。", "跑通核心流程后再考虑会员订阅或与保险平台合作导流变现。"),
    ("面向国内出海开发者收费（如 9.9 元/次或包月订阅）。", "面向国内出海开发者收费（如包月订阅）。"),
    ("在小红书/B站/知识星球付费分发，单份定价 29-99 元。", "在小红书/B站/知识星球付费分发。"),
    ("找到已有需求帖，直接私信报价，单次服务定价 200-500 元", "找到已有需求帖，直接私信报价"),
    ("面向中小企业销售团队，月订阅定价 299-999 元；", "面向中小企业销售团队"),
    ("挂一个代运营服务，月费定价 99-299 元，用真实订单验证付费意愿。", "挂一个代运营服务，用真实订单验证付费意愿。"),
    ("上架少数派商店，采用买断制定价（¥68-128）测试付费意愿。", "上架少数派商店，采用买断制定价测试付费意愿。"),
    ("开发一款中文截图分享工具，定价 ¥18-30 买断", "开发一款中文截图分享工具"),
    ("用内容吸引精准用户，同时测试付费意愿（比如 99 元/月的订阅）。", "用内容吸引精准用户，同时测试付费意愿。"),
    ("挂一个小额付费版本，先卖 9.9-29 元试水，看有没有人愿意付钱", "挂一个小额付费版本，先卖试水，看有没有人愿意付钱"),
    ("提供代处理服务，每单 5-20 元，验证付费意愿后再考虑做工具产品", "提供代处理服务，验证付费意愿后再考虑做工具产品"),
    ("定价参考国内健身 App 主流订阅价格（月费 30-98 元区间）。", "定价参考国内健身 App 主流订阅价格。"),
    ("上架「提示词包」，定价 29-49 元一次性买断，用原作者的定价逻辑（早鸟价→正式价）制造紧迫感。",
     "上架「提示词包」，用原作者的定价逻辑（早鸟价→正式价）制造紧迫感。"),
    ("按次收费（参考同类服务定价 50-200 元/次）。", "按次收费。"),
    ("提供一次性配置，一次性收费 $200-500，在独立站论坛获客。", "提供一次性配置，一次性收费，在独立站论坛获客。"),
]


def test_an_amount_is_sourced_only_when_the_material_states_the_same_sum():
    bad = llm.unsourced_amounts
    assert bad(TAIL, "a post about AI influencers") == ["99-199 元"] and bad(MID, "") == ["500-2000 元"]
    assert bad("买断制定价（¥68-128）测试付费意愿", "") == ["¥68-128"]
    assert bad("收 9.9 元打赏或知识星球会员", "") == ["9.9 元"]
    # written in the post, in whatever notation
    assert bad("写一篇「每月省 1000 美元」的中文实操教程", "saves us $1,000 a month on CI") == []
    assert bad("拆解「从0到$8m收购」", "sold for $8M last year") == []
    assert bad("自称月入 5 万美元", "hit 50k MRR in March") == []
    assert bad("对标团队版，定价可参考海外 $89/月", "Team plan: $89/mo") == []
    assert bad("年收入 1000 万美元", "expects $10 million in revenue") == []
    assert bad("定价 99-199 元", "国内同类卖 99-199 元") == []
    # one end of a range missing from the material → the range is made up
    assert bad("定价 99-299 元", "国内同类卖 99 元") == ["99-299 元"]
    # a bare number in the material is not a price: dates, votes and rule scores must not vouch for one
    assert bad("定价 99 元/月", "posted 2026-12-20 · 99 upvotes · 首发距今 48 小时（+15）") == ["99 元"]
    # numbers that are not money, and 元 / 块 / 刀 inside other words
    assert bad("先接 3-5 单验证需求，发 20 条测试内容，用 8GB 显卡，做区块链 3 块链和 2 刀具", "") == []


@pytest.mark.parametrize("before,after", REAL)
def test_the_amount_goes_and_the_sentence_stays_whole(before, after):
    assert llm.price_free([before], "") == ([after], 1)
    assert not llm._MONEY.search(after) and not llm._DANGLING.search(after)
    assert llm.price_free([after], "") == ([after], 0)                       # nothing more to take


def test_only_the_sentences_with_a_made_up_amount_are_touched():
    kept = "写一篇「每月省 1000 美元」的教程（参考 Notion 的做法）"
    ideas, cut = llm.price_free([TAIL, kept, {"odd": 1}, "注册一个账号先发 20 条内容"], "saves $1000 a month")
    assert cut == 1 and ideas == [TAIL_CUT, kept, {"odd": 1}, "注册一个账号先发 20 条内容"]
    same = ["a", "b"]
    assert llm.price_free(same, "") == (same, 0)
    # a spelling the rule does not know still loses the amount
    out, _ = llm.price_free(["首发价拟定 99 元起步，后面再调"], "")
    assert not llm._MONEY.search(out[0]) and out[0].startswith("首发价") and out[0].endswith("后面再调")


def _event():
    it = RawItem(source="x", layer="discussion", external_id="1", url="https://x.com/a/status/1",
                 title="AI influencer agency doing $22k/mo with six people", text="We charge brands per post.",
                 published_at=NOW - timedelta(hours=3), metrics={"likes": 200})
    return build_event("x:1", [it])


def test_a_new_verdict_is_cleaned_before_it_is_stored(monkeypatch):
    for k, v in (("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "deepseek/x")):
        monkeypatch.setenv(k, v)
    ev = _event()
    bd = Lens.load().score(ev, now=NOW)
    verdict = {"opportunity_score": 62, "barrier_type": "复刻差", "one_liner_zh": "自称月入 2.2 万美元", "barrier_desc_zh": "国内没人做",
               "bridge_ideas_zh": ["拆解这个团队月入 2.2 万美元的做法，写成中文长文", TAIL, "注册一个账号先发 20 条内容"], "risk_zh": "r"}
    calls = []

    def call(user, client=None, system=None, max_tokens=0, model=None):
        calls.append(user)
        return json.dumps(verdict, ensure_ascii=False)
    monkeypatch.setattr(llm, "_call", call)
    out = llm.enrich(ev, bd)
    assert out["opportunity_score"] == 62 and out["one_liner_zh"] == "自称月入 2.2 万美元" and len(calls) == 1   # no second call
    assert out["bridge_ideas_zh"] == ["拆解这个团队月入 2.2 万美元的做法，写成中文长文",          # $22k is in the post
                                      TAIL_CUT, "注册一个账号先发 20 条内容"]


def test_scrub_script_rewrites_stored_steps_and_cards_only_where_needed(tmp_path, capsys):
    db = str(tmp_path / "fs.db")
    store = Store(db)
    from firstsignal.eventstore import EventStore
    EventStore(store)
    conn = store.conn

    def add(eid, ideas, text):
        url = f"https://example.com/{eid}"
        conn.execute("INSERT INTO raw_items VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("rss", eid, "primary", url, f"post {eid}", text, "", NOW.isoformat(), "{}", NOW.isoformat()))
        conn.execute("INSERT INTO events (id, canonical_key, title, score, barrier_type, breakdown_json, first_seen, first_source,"
                     " layer_first_seen_json, items_json, llm_json, lens, updated_at, board) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (eid, url, f"post {eid}", 55, "复刻差", "{}", NOW.isoformat(), "rss", "{}",
                      json.dumps([{"source": "rss", "url": url, "title": f"post {eid}"}]),
                      json.dumps({"opportunity_score": 55, "headline_zh": "h", "bridge_ideas_zh": ideas, "_v": 5}, ensure_ascii=False),
                      "barrier_gap", NOW.isoformat(), "tech"))
        md = "🟡 情报卡\n\n### 评分\n| 合计 | 99 元 |\n\n### 下一步 3 件事 / 适配\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(ideas, 1)) \
             + "\n\n主要风险：r\n### 闲鱼人工抽检\n- 记录：价格跌到 9.9 = 窗口在关\n"
        conn.execute("INSERT INTO cards (event_id, lens, score, breakdown, markdown, created_at, review_due) VALUES (?,?,?,?,?,?,?)",
                     (eid, "barrier_gap", 55, "{}", md, NOW.isoformat(), NOW.isoformat()))

    add("made-up", [TAIL, "注册一个账号先发 20 条内容", MID], "nothing about prices here")
    add("sourced", ["对标团队版，定价可参考海外 $89/月", "b", "c"], "Team plan is $89/mo")
    add("plain", ["a", "b", "c"], "x")
    # a v3 brief keeps its own copy of 「下一步」 (with hours); a v2 brief's first_steps are its own old list
    from firstsignal import launch
    launch.Launch(store)
    v3 = {"summary_zh": "s", "steps_basis": "judgement", "budget_cny": 300,
          "first_steps": [{"step_zh": TAIL, "hours": 6}, {"step_zh": "注册一个账号先发 20 条内容", "hours": 3}, {"step_zh": MID, "hours": 8}]}
    v2 = {"summary_zh": "s", "first_steps": [{"step_zh": "挂闲鱼预售，定价 99 元", "hours": 2}]}
    for eid, v, data in (("made-up", 3, v3), ("plain", 2, v2)):
        conn.execute("INSERT INTO launch_briefs (event_id, data, n_items, v, created_at) VALUES (?,?,?,?,?)",
                     (eid, json.dumps(data, ensure_ascii=False), 1, v, NOW.isoformat()))
    conn.commit()
    store.close()

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import scrub_next_steps
    before = sqlite3.connect(db).execute("SELECT id, llm_json FROM events ORDER BY id").fetchall()
    assert scrub_next_steps.main(db, apply=False) == 0
    assert sqlite3.connect(db).execute("SELECT id, llm_json FROM events ORDER BY id").fetchall() == before   # report only
    assert "1 verdicts and 1 cards and 1 briefs" in capsys.readouterr().out
    assert scrub_next_steps.main(db, apply=True) == 0
    c = sqlite3.connect(db)
    got = {r[0]: json.loads(r[1]) for r in c.execute("SELECT id, llm_json FROM events")}
    assert got["made-up"]["bridge_ideas_zh"] == [TAIL_CUT, "注册一个账号先发 20 条内容", MID_CUT]
    assert got["made-up"]["opportunity_score"] == 55 and got["made-up"]["_v"] == 5 and got["made-up"]["headline_zh"] == "h"
    assert {k: v for k, v in got.items() if k != "made-up"} == {r[0]: json.loads(r[1]) for r in before if r[0] != "made-up"}
    cards = dict(c.execute("SELECT event_id, markdown FROM cards"))
    assert "定价" not in cards["made-up"] and f"1. {TAIL_CUT}" in cards["made-up"] and f"3. {MID_CUT}" in cards["made-up"]
    assert "| 合计 | 99 元 |" in cards["made-up"] and "价格跌到 9.9" in cards["made-up"]        # only the three lines
    assert "$89/月" in cards["sourced"]
    briefs = {r[0]: json.loads(r[1]) for r in c.execute("SELECT event_id, data FROM launch_briefs")}
    # the brief's copy is cleaned the same way, so it still equals the judgement's list (not "stale"); hours stay
    assert briefs["made-up"]["first_steps"] == [{"step_zh": TAIL_CUT, "hours": 6}, {"step_zh": "注册一个账号先发 20 条内容", "hours": 3},
                                                {"step_zh": MID_CUT, "hours": 8}]
    assert [s["step_zh"] for s in briefs["made-up"]["first_steps"]] == launch.next_steps(got["made-up"])
    assert briefs["made-up"]["budget_cny"] == 300 and briefs["plain"] == v2                      # an old brief is not shown, not touched
    assert scrub_next_steps.find(c) == []                                                        # nothing left to do
