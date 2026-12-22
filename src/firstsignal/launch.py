"""From "a card to read" to "a project to run": what turns a lead into something a user comes back to.

  stage     how far the Chinese market already is on this lead (early / selling / crowded) — rule-based,
            from the judge's own fact checklist and the V2EX post count; never invented
  brief     a deep, do-this-next write-up of one lead (who earns, evidence quotes checked against the
            source text, what exists in China, first steps, cost, when to quit, required skills)
  fit       how well a lead matches what one user can do (skills / hours / money) — plain arithmetic
  projects  the leads a user saved, with status, notes and income: the reason to come back
  reviews   the outcome loop: 3 / 7 / 30 days later, look again and record then-vs-now
  tools     starter texts for acting on a lead (闲鱼 listing, tutorial outline, landing page copy)

Only the tech board is covered: stocks and crypto are event intel, not projects to run.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import llm, lookup
from .storage import Store

log = logging.getLogger("firstsignal.launch")

SCHEMA = """
CREATE TABLE IF NOT EXISTS launch_profiles (
    user_id INTEGER PRIMARY KEY, skills TEXT NOT NULL DEFAULT '[]', hours_per_week INTEGER NOT NULL DEFAULT 0,
    budget_cny INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS launch_briefs (
    event_id TEXT PRIMARY KEY, data TEXT NOT NULL, n_items INTEGER NOT NULL DEFAULT 0, v INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS launch_projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, event_id TEXT NOT NULL, title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'todo', note TEXT NOT NULL DEFAULT '', income_cny INTEGER, score_then REAL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (user_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_launch_projects_event ON launch_projects(event_id);
CREATE TABLE IF NOT EXISTS launch_reviews (
    event_id TEXT NOT NULL, day INTEGER NOT NULL, ts TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (event_id, day)
);
CREATE TABLE IF NOT EXISTS launch_tools (
    user_id INTEGER NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, event_id, kind)
);
"""

# v2: Serper / Tavily price look-up and Google Trends in the material
# v3: no total is written by the model any more. It is handed the judgement's 「下一步」 (the one action list the
#     page shows) and gives hours per entry and what has to be paid for (cost_items); the brief keeps its own copy
#     of that list, the program adds up, and days are worked out per user.
# v4: the model reads the posts themselves. Stored events keep only title and URL of each item, so up to v3 the
#     「原始材料」 of every brief was a list of headlines: with_text() now fetches the text from raw_items.
BRIEF_VERSION = 4
BRIEF_SHOWN_FROM = 1  # older briefs stay readable (see shown()) until write_due_briefs rewrites them (budget permitting)
# write_due_briefs rewrites briefs below this version. v3 briefs keep their search snippets, so taking one to v4
# costs one model call and no search. A v1 / v2 brief did not keep them: its rewrite buys the searches again
# (2 Serper + up to 1 Tavily) and waits while the day's search budget is used up. FS_BRIEF_REWRITE_BELOW overrides.
BRIEF_REWRITE_BELOW = 4
DEFAULT_USD_CNY = 7.2  # yuan per US dollar for cost items quoted in dollars; FS_USD_CNY overrides (a fixed rate, not a live quote)
FIT_WEEKS = 2  # a first test that takes more than this many weeks of the user's spare hours counts against the fit
MAX_COST_ITEMS = 8
CHECKPOINTS = (3, 7, 30)  # days after a lead was first seen
SKILLS = {
    "code": "会写代码", "design": "会设计", "video": "会剪视频", "writing": "会写文章/做内容",
    "ops": "会运营/投放", "sales": "会销售/谈客户", "english": "英文读写没问题",
}
STATUSES = {"todo": "想做", "doing": "在做", "won": "已出单", "dropped": "放弃了"}
STAGES = {"early": "刚冒头", "selling": "已有人在做", "crowded": "已经拥挤", "unknown": "未判断"}
CROWDED_POSTS, SELLING_POSTS = 20, 3  # V2EX posts mentioning the product
# 博查: Chinese web pages (of the top ~50 in 30 days) that really name it. Unlike the V2EX keyword count this is
# rarely a collision — 27 of 30 live leads on 2026-12-18 had 0, the ones with hits were about the same thing.
CROWDED_WEB, SELLING_WEB = 10, 3


def web_hits_of(verdict: dict[str, Any] | None) -> int | None:
    web = ((verdict or {}).get("zh_check") or {}).get("web") if isinstance((verdict or {}).get("zh_check"), dict) else None
    return int(web["hits"]) if isinstance(web, dict) and web.get("hits") is not None else None


class LaunchError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).astimezone(timezone.utc).isoformat()


def _uid(user: dict[str, Any] | None) -> int:
    return int(user["id"]) if user else 0  # 0 = the single user of open mode


# ───────────────────────── stage (window) ─────────────────────────

def stage(verdict: dict[str, Any] | None, review_total: int | None = None, relevance: str | None = None,
          grew: int | None = None, web_hits: int | None = None) -> dict[str, str]:
    """Where the Chinese market is on this lead. Uses only what was observed: the judge's reading of the
    source material (checks.cn_supply) and the number of V2EX posts (at judging time or at the last review).

    The post count comes from a keyword search and is often off-topic ("Pocket" finds browser extensions), so a
    middling count only counts when the brief looked at the hits and called them relevant (`relevance`), and a
    count the brief called unrelated is ignored. `grew` = posts added since the first check: growth on the same
    search term is a real signal even when the term is fuzzy, because the off-topic hits were already there.
    `web_hits` = Chinese web pages naming it (博查, latest look-back or the first check); when known it outranks the
    V2EX count, and 0 web pages means a big V2EX count was a keyword collision."""
    v = verdict or {}
    web = web_hits if web_hits is not None else web_hits_of(v)
    supply = str((v.get("checks") or {}).get("cn_supply") or "").strip()
    zh = v.get("zh_check") or {}
    total = review_total if review_total is not None else (zh.get("total") if isinstance(zh, dict) else None)
    related, unrelated = relevance == "相关", relevance == "不相关"
    parts = []
    if supply:
        parts.append(f"研判读原文后认为国内同类「{supply}」")
    if total is not None:
        parts.append(f"V2EX 上按关键词搜到 {total} 条帖子" + ("，但看标题和这件事无关" if unrelated and total else "")
                     + (f"，比第一次查多了 {grew} 条" if grew and grew > 0 else ""))
    if web is not None:
        parts.append(f"全网中文网页近 30 天有 {web} 篇提到")
    if not parts:
        return {"key": "unknown", "label": STAGES["unknown"], "why": "还没有足够的信息判断国内进展"}
    # A big post count only means "crowded" once the hits were read and found to be about this lead: on real
    # leads a fuzzy search term routinely returns 20+ unrelated posts.
    v2ex_ok = web is None or web > 0  # with 0 web pages, V2EX keyword hits are collisions
    if supply.startswith("很多") or (web is not None and web >= CROWDED_WEB) \
            or (total is not None and total >= CROWDED_POSTS and related and v2ex_ok):
        key = "crowded"
    elif supply.startswith("有一些") or (web is not None and web >= SELLING_WEB) \
            or (total is not None and total >= SELLING_POSTS and related and v2ex_ok) \
            or (grew is not None and grew >= SELLING_POSTS):
        key = "selling"
    else:
        key = "early"
    tail = "查了 V2EX 和全网中文网页（博查），仅供参考" if web is not None else "只查了一个中文社区，仅供参考"
    return {"key": key, "label": STAGES[key], "why": "；".join(parts) + "。" + tail}


def blocked_reason(ev: dict[str, Any]) -> str | None:
    """Leads we do not turn into a how-to: red-line material, or no lawful angle left by the judge."""
    v = ev.get("llm") or {}
    if (ev.get("board") or "tech") != "tech":
        return "这个板块只做事件情报，不提供创业简报和执行文案"
    if (ev.get("hits") or {}).get("risk_flagged"):
        return "这条线索涉及平台条款或合规风险，只作为需求信号展示，不提供执行方案"
    if str((v.get("checks") or {}).get("red_line") or "").startswith("是"):
        return "这条线索里出现了倒卖账号、规避风控一类做法，只作为需求信号展示，不提供执行方案"
    if v.get("opportunity_score") == 0:
        return "这条线索没有合规的做法，不提供执行方案"
    return None


# ───────────────────────── fit ─────────────────────────

def fit(profile: dict[str, Any] | None, brief: dict[str, Any] | None) -> dict[str, Any] | None:
    """Match one user's skills / time / money against what the brief says the project needs."""
    if not profile or not brief:
        return None
    have = set(profile.get("skills") or [])
    need = [s for s in brief.get("skills") or [] if s in SKILLS]
    reasons: list[dict[str, Any]] = []
    score = 100.0
    for s in need:
        ok = s in have
        reasons.append({"ok": ok, "text": f"需要「{SKILLS[s]}」，" + ("你会" if ok else "你没勾这一项")})
    if need:
        score -= 45.0 * sum(1 for s in need if s not in have) / len(need)
    # Time and money are compared on ONE entry of 「下一步」: the one with the fewest hours. The entries are usually
    # alternative ways in, not a sequence, so asking a user to afford all of them would understate the fit. It fits
    # when that entry can be done within FIT_WEEKS weeks of the user's hours. Old briefs have no such hours.
    steps, pick = steps_of(brief), lightest(brief)
    my_hours, my_money = _int(profile.get("hours_per_week")), _int(profile.get("budget_cny"))
    if pick:
        n, hours = pick
        ok = my_hours * FIT_WEEKS >= hours
        work = (f"按「下一步」里工时最少的第 {n} 条算" if len(steps) > 1 else "按「下一步」这一条算") + f"，要干约 {hours} 小时"
        if not my_hours:
            line = f"{work}；你填的每周能投入时间是 0 小时"
        elif ok:
            line = f"{work}；你每周 {my_hours} 小时，大约 {days_of_work(hours, my_hours)} 天能干完"
        else:
            line = f"{work}；你每周 {my_hours} 小时，要 {days_of_work(hours, my_hours)} 天左右，超过 {FIT_WEEKS} 周了"
        reasons.append({"ok": ok, "text": line})
        if not ok:
            score -= 30.0 * (1 - my_hours * FIT_WEEKS / hours)
    basis = money_basis(brief)
    if basis == "items":
        # the same entry's cost items; all of them when there is no such entry or an item names no entry
        items = [c for c in brief.get("cost_items") or [] if isinstance(c, dict)]
        if pick and all(c.get("step") is not None for c in items):
            items, scope = [c for c in items if c.get("step") == pick[0]], "这一条"
        else:
            scope = f"{len(steps)} 条都做完" if len(steps) > 1 else "到第一次试水"
        money, est, unpriced = _sum_items(items)
        if money:
            ok = my_money >= money
            need = (f"{scope}{'至少' if unpriced else ''}要花 {money} 元"
                    + ("（都是估计）" if est >= money else f"（其中 {est} 元是估计）" if est else ""))
            reasons.append({"ok": ok, "text": f"{need}，你能拿出 {my_money} 元"})
            if not ok:
                score -= 25.0 * (1 - my_money / money)
        elif not unpriced:
            reasons.append({"ok": True, "text": "这一条不用先花钱" if scope == "这一条" else "不用先花钱就能开始"})
    elif basis == "model_estimate":  # v1 / v2: one total written by the model, said to be a guess
        money = _int(brief.get("budget_cny"))
        if money:
            ok = my_money >= money
            reasons.append({"ok": ok, "text": f"AI 估计启动要花 {money} 元左右（没有明细，没核对过），你能拿出 {my_money} 元"})
            if not ok:
                score -= 25.0 * (1 - my_money / money)
        elif brief.get("budget_cny") == 0:
            reasons.append({"ok": True, "text": "基本不用花钱就能开始（AI 估计，没核对过）"})
    score = round(max(0.0, min(100.0, score)))
    label = "很适合你" if score >= 80 else "可以试试" if score >= 55 else "不太适合"
    return {"score": score, "label": label, "reasons": reasons}


def _int(v: Any) -> int:
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


def next_steps(verdict: dict[str, Any] | None) -> list[str]:
    """「下一步」: the judgement's own ideas (at most 3), the one action list a lead shows."""
    ideas = (verdict or {}).get("bridge_ideas_zh") or []
    ideas = [ideas] if isinstance(ideas, str) else ideas if isinstance(ideas, list) else []
    return [s.strip() for s in ideas if isinstance(s, str) and s.strip()][:3]


def steps_of(brief: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The brief's own copy of 「下一步」 with the hours estimated for each entry (v3). [] for v1 / v2 briefs: their
    first_steps were a second list the model wrote for itself, which no page shows any more — its hours are not used."""
    steps = (brief or {}).get("first_steps")
    if (brief or {}).get("steps_basis") != "judgement" or not isinstance(steps, list):
        return []
    return [s for s in steps if isinstance(s, dict)]


def total_hours(brief: dict[str, Any] | None) -> tuple[int, int]:
    """(hours to do every entry of 「下一步」, entries that give no hours): the entries' hours added up."""
    hours = [_int(s.get("hours")) for s in steps_of(brief)]
    return sum(hours), sum(1 for h in hours if h <= 0)


def lightest(brief: dict[str, Any] | None) -> tuple[int, int] | None:
    """(number, hours) of the 「下一步」 entry with the fewest hours — the first of them on a tie; None without hours."""
    known = [(_int(s.get("hours")), n) for n, s in enumerate(steps_of(brief), 1) if _int(s.get("hours")) > 0]
    return (min(known)[1], min(known)[0]) if known else None


def days_of_work(hours: int, hours_per_week: int) -> int:
    """Calendar days to get `hours` of work done at `hours_per_week`, spread evenly. Working time only."""
    return max(1, math.ceil(hours * 7 / hours_per_week))


def first_test_time(brief: dict[str, Any] | None, profile: dict[str, Any] | None) -> dict[str, Any]:
    """Hours for 「下一步」 (all entries, and the lightest one), and the days that takes one user. Days are never
    guessed: they exist only when the user saved how many hours a week they have (launch_profiles.hours_per_week > 0);
    `basis` says why not otherwise."""
    hours, no_hours = total_hours(brief)
    weekly = _int((profile or {}).get("hours_per_week"))
    basis = ("old_brief" if (brief or {}).get("steps_basis") != "judgement" else "no_hours" if not hours
             else "no_profile" if not profile else "no_weekly_hours" if not weekly else "profile")
    pick = lightest(brief)
    return {"steps": len(steps_of(brief)), "hours": hours, "steps_without_hours": no_hours, "basis": basis,
            "lightest": {"n": pick[0], "hours": pick[1],
                         "days": days_of_work(pick[1], weekly) if basis == "profile" else None} if pick else None,
            "hours_per_week": weekly if basis == "profile" else None,
            "days": days_of_work(hours, weekly) if basis == "profile" else None}


def money_basis(brief: dict[str, Any]) -> str:
    """Where a brief's budget_cny comes from: "items" (cost items added up by the program), "model_estimate"
    (v1 / v2: one number written by the model, never checked) or "unknown" (no usable figure)."""
    if brief.get("budget_basis") in ("items", "unknown"):
        return brief["budget_basis"]
    return "unknown" if brief.get("budget_cny") is None else "model_estimate"


# ───────────────────────── brief ─────────────────────────

BRIEF_SYSTEM = (
    "你是创业项目分析员。读者是想在中国做点小生意的普通人，手里有一条海外线索，想知道值不值得动手、第一步怎么走。"
    "你只能依据给你的材料写，材料里没有的事实一律写「材料里没有」，不要脑补数字、公司、价格和案例。\n"
    "输出一个 JSON 对象，字段如下：\n"
    "summary_zh：一两句话说清这个项目是什么、在国内怎么做。\n"
    "who_earns_zh：材料里谁在赚钱、靠什么赚、赚了多少。收入只是作者自己说的要写「自称」；材料里没人赚到钱就直说。\n"
    "evidence：数组，最多 4 条，每条 {\"quote\": 从「原始材料」或「补充检索结果」部分逐字抄下来的一句原文（不要翻译、不要改写；"
    "不要抄研判、风险、中文社区检索这些我们自己写的话）, \"source\": 来源名或网站, \"note_zh\": 这句话说明了什么}。"
    "找不到能当证据的话，就少写或写空数组。\n"
    "cn_status_zh：国内现在什么情况。只根据材料里的「中文社区检索结果」和研判核对项来写，写清楚依据是什么；"
    "没有检索结果就写「还没查过国内情况」。\n"
    "cn_hits_relevant：中文社区检索到的帖子和这件事有没有关系，看例帖标题判断，只能写「相关」「不相关」「看不出」之一"
    "（关键词搜索经常搜到同名但无关的东西）。\n"
    "price_zh：价位。先看「原始材料」和「补充检索结果」：海外这个产品本身怎么收费、国内同类卖多少钱，分开写，"
    "每个价格后面用括号注明出自哪个网站（检索结果标着「网站不明」的写「Google 搜索摘要」，不要写 google.com），数字照原文抄。都没有价格时写「材料里没有价格数据」，并给出 2-3 个可以自己去闲鱼/淘宝搜的关键词。"
    "绝对不要编价格，也不要换算出原文里没有的数字。\n"
    "step_hours：数组。材料最后有一份「下一步清单」，是研判给的，也是读者在页面上看到的唯一一份行动清单；"
    "它常常是并列的几种做法，不一定是先后几步。不要改写它，不要增减，也不要自己另写一套步骤。"
    "清单里有几条就写几条，每条 {\"n\": 清单里的序号, \"hours\": 你自己动手把这一条做到第一次验证要几小时"
    "（整数，每一条都要写；只算自己干活的时间，不算等别人回复、审核、发货的时间）}。"
    "每一条都按一个花钱很少、很快就能做完的验证动作来估：先用最小的办法试一次，看有没有人留联系方式、愿不愿意付钱，"
    "不要按把它做成熟来估。清单是空的就写空数组 []。\n"
    "cost_zh：一句话说清要花什么钱，只说钱花在什么上，金额不写在这里。\n"
    "cost_items：数组，把照「下一步清单」做到第一次验证之前必须花钱买的东西一样一样列出来，每样 {\"step\": 这笔钱是清单里第几条要花的（序号）, "
    "\"item_zh\": 买的是什么, \"amount\": 金额（只写数字，不带单位）, \"currency\": \"CNY\" 或 \"USD\", \"source\": 这个金额出自哪个网站或来源名}。"
    "几条都要用的同一样东西只列一次，记在序号最小的那一条上。"
    "金额在「原始材料」或「补充检索结果」里有的，数字和币种都照原文抄，原文标的是美元就写 USD，不要自己换算成人民币；"
    "按月或按年收费的只写一期的价格，并在 item_zh 里写明是多久的。材料里找不到金额的，按常识估一个，source 必须写「估计」"
    "（只有这里的 amount 和 step_hours 的 hours 允许你自己估数字；「下一步清单」里出现的金额不算出处）。"
    "不要写合计，也不要写一共要几天、每周几小时，这些由程序来算；不用花钱就写空数组 []。\n"
    "skills：做这件事必须会的技能，从 [code, design, video, writing, ops, sales, english] 里选 1-3 个，不要多选。"
    "按这条线索最主要的赚钱做法来选：要照着做一个产品、工具或应用就选 code；靠视频内容选 video；要找企业或商家谈单选 sales；"
    "只有主要靠写教程、写文章赚钱时才选 writing，不要每条都选它。\n"
    "difficulty：1 容易上手 / 2 需要一定经验 / 3 有明显门槛。\n"
    "window_zh：这个机会大概还能做多久、为什么。看不出来就写「材料不足以判断」。\n"
    "quit_if_zh：出现什么情况就该停手（给出具体可观察的信号）。\n"
    "fit_zh：适合什么人做、不适合什么人做。\n"
    "risk_zh：平台条款、国内合规和商业上的主要风险。\n"
    "合规要求：只给合规的做法（中文教程和内容、基于官方接口的产品、国产同类替代、企业合规接入、本地化服务）；"
    "不写倒卖或代开账号、规避实名或平台风控、转售他人授权、代充、跑分、资金出境一类做法。"
    "这段要求是你写作时要守的规矩，不要把它原样抄进任何字段，每个字段都要写这条线索自己的具体内容。"
    "全部用大白话，不要出现「门槛差」「复刻差」「信息差」「套利」「出海」这些词。只输出 JSON。"
)

TOOL_SYSTEMS = {
    "xianyu": (
        "你帮人写闲鱼商品文案。根据给你的项目材料，写一条可以直接发布的服务类商品：\n"
        "第一行是标题（不超过 30 个字）；空一行；然后是正文（120-220 字）：能帮买家解决什么、具体交付什么、"
        "多久交付、需要买家提供什么、售后怎么算。最后单独一行写「价格：（先搜同类挂单再定，不要低于自己的时间成本）」。\n"
        "要求：不夸大、不承诺收益、不写「稳赚」「躺赚」；不写任何倒卖账号、代充、规避平台规则的内容；"
        "材料里的收入数字不要写进文案。只输出文案本身。"
    ),
    "tutorial": (
        "你帮人规划一篇中文教程。根据给你的项目材料，输出教程大纲：\n"
        "第一行是标题；第二行写「适合谁看：…」；然后列 6-10 节，每节一行「第 N 节 小标题：这一节讲什么、读者学完能做到什么」；"
        "最后一行写「可以放的截图或演示：…」。\n"
        "要求：只教合规的用法；材料里没有的功能不要写；不写规避地区限制、实名或平台风控的方法。只输出大纲本身。"
    ),
    "landing": (
        "你帮人写产品落地页文案。根据给你的项目材料，输出：\n"
        "主标题（不超过 16 字）；副标题（一句话）；三个卖点（每个一行：小标题 + 一句说明）；"
        "适合谁用（一行）；三个常见问题及回答；按钮文字（不超过 8 字）。\n"
        "要求：不夸大、不承诺收益；不要编造用户数、好评和案例；涉及第三方产品名时说明与对方没有隶属关系。只输出文案本身。"
    ),
}
TOOL_LABELS = {"xianyu": "闲鱼文案", "tutorial": "中文教程大纲", "landing": "落地页文案"}


def with_text(conn: sqlite3.Connection, ev: dict[str, Any], max_items: int = 8) -> dict[str, Any]:
    """`ev` with the text of its first `max_items` posts filled in from raw_items (a copy; `ev` is not changed).
    Stored events carry title and URL only — without this the model writes a brief from headlines, and an
    evidence quote or a price can only ever be matched against a title."""
    items = [dict(it) if isinstance(it, dict) else it for it in ev.get("items") or []]
    head = [it for it in items[:max_items] if isinstance(it, dict) and it.get("url") and not it.get("text")]
    if head:
        urls = list({it["url"] for it in head})
        texts: dict[tuple[str, str], str] = {}
        try:
            rows = conn.execute(f"SELECT url, source, text FROM raw_items WHERE url IN ({','.join('?' * len(urls))})", urls).fetchall()
        except sqlite3.Error as e:  # a brief from headlines is still better than none
            log.warning("post text for %s: %s", ev.get("id"), e)
            rows = []
        for url, source, text in rows:
            for key in ((url, source), (url, "")):  # the same URL can come in through two sources: prefer the item's own
                if len(text or "") > len(texts.get(key, "")):
                    texts[key] = text
        for it in head:
            it["text"] = texts.get((it["url"], str(it.get("source") or ""))) or texts.get((it["url"], "")) or ""
    return ev | {"items": items}


def _material(ev: dict[str, Any], max_items: int = 8, chars: int = 700) -> str:
    v = ev.get("llm") or {}
    lines = [f"线索标题：{v.get('headline_zh') or ev.get('title_zh') or ev.get('title')}", f"原始标题：{ev.get('title')}"]
    for label, key in (("这是什么", "what_zh"), ("为什么值得看", "one_liner_zh"), ("国内卡在哪", "barrier_desc_zh"),
                       ("收入说法可信度", "claim_status"), ("主要风险", "risk_zh")):
        if v.get(key):
            lines.append(f"{label}：{v[key]}")
    checks = v.get("checks") or {}
    if checks:
        lines.append("研判核对项：" + "；".join(f"{k}={checks[k]}" for k in ("paid", "paid_quote", "heat", "gap", "gap_detail",
                                                                       "cn_supply") if checks.get(k)))
    zh = v.get("zh_check")
    if isinstance(zh, dict):
        ex = "；".join(x.get("title", "") for x in zh.get("examples") or [])
        lines.append(f"中文社区检索结果：在 V2EX 全站搜「{zh.get('term')}」共 {zh.get('total')} 条帖子"
                     + (f"，最早 {str(zh.get('first_seen'))[:10]}" if zh.get("first_seen") else "")
                     + (f"，例如：{ex}" if ex else ""))
        web = zh.get("web")
        if isinstance(web, dict):
            wex = "；".join(f"{x.get('title', '')}（{x.get('site') or ''}）" for x in web.get("examples") or [])
            lines.append(f"全网中文网页（博查）：近 {web.get('days', 30)} 天前 {web.get('results')} 条结果里 {web.get('hits')} 篇提到「{web.get('term')}」"
                         + (f"，例如：{wex}" if wex else ""))
    else:
        lines.append("中文社区检索结果：（没有查过）")
    tr = ev.get("trend")
    if isinstance(tr, dict) and tr.get("label"):
        lines.append(f"海外搜索热度（Google Trends，近 90 天，搜「{tr.get('term')}」）：{tr['label']}")
    lines.append("原始材料：")
    lines.append(_raw(ev, max_items, chars))
    look = _lookup_text(ev.get("lookup"))
    if look:
        lines.append("补充检索结果（搜索引擎返回的网页摘要，可以引用，引用时注明网站）：")
        lines.append(look)
    return "\n".join(lines)


def _lookup_text(look: dict[str, Any] | None) -> str:
    if not isinstance(look, dict):
        return ""
    return "\n".join(f"- 【{r.get('site')}·{r.get('via')}】{r.get('title')} {r.get('url')}\n  {r.get('snippet')}"
                     for r in look.get("results") or [])


def _raw(ev: dict[str, Any], max_items: int = 8, chars: int = 700) -> str:
    """The source posts themselves — the only text an evidence quote may come from."""
    return "\n".join(f"- 【{it.get('source')}】{it.get('title')} {it.get('url')}\n  {(it.get('text') or '')[:chars]}"
                     for it in (ev.get("items") or [])[:max_items])


def _norm(s: str) -> str:
    return re.sub(r"[\s\"'“”‘’`*_]+", "", s or "").lower()


def price_checked(price_zh: str, hay: str) -> bool | None:
    """Every price written in price_zh must appear in the material (digits as written). None = no price given."""
    from .lookup import PRICE
    nums = [re.sub(r"[^\d.]", "", m.group()).strip(".") for m in PRICE.finditer(price_zh or "")]
    nums = [n for n in nums if n]
    if not nums:
        return None
    flat = re.sub(r"(?<=\d),(?=\d{3})", "", hay or "")
    return all(n in flat for n in nums)


# ───────────── money: cost items checked against the material, added up here ─────────────

def usd_cny() -> float:
    """Yuan per US dollar used for cost items quoted in dollars: FS_USD_CNY, else DEFAULT_USD_CNY."""
    raw = os.environ.get("FS_USD_CNY")
    if not raw:
        return DEFAULT_USD_CNY
    try:
        rate = float(raw)
    except ValueError:
        rate = 0.0
    if not 1 <= rate <= 100:  # also catches nan and a rate entered the wrong way round (0.14)
        log.warning("FS_USD_CNY=%r is not a usable rate, using %s", raw[:20], DEFAULT_USD_CNY)
        return DEFAULT_USD_CNY
    return rate


_CURRENCIES = {"cny": "CNY", "rmb": "CNY", "元": "CNY", "人民币": "CNY", "¥": "CNY", "￥": "CNY",
               "usd": "USD", "us$": "USD", "$": "USD", "美元": "USD", "美金": "USD"}
_CNY_MARKS = {"¥", "￥", "rmb", "cny", "人民币", "元", "块"}
_USD_MARKS = {"$", "us$", "usd", "美元", "美金", "刀", "dollar", "dollars"}
# A number written as a price: a currency sign or word right before or after it. "$200M" / "5 万元" / "600K" are
# magnitudes, not the number itself, and are skipped; so is anything in a currency we do not convert (€, £, HK$).
_PRICED = re.compile(
    r"(?P<pre>(?:US\$|[A-Za-z]{1,3}\$|[$¥￥€£]|RMB|CNY|USD|人民币)\s?)?"
    r"(?<![\d.])(?P<num>\d+(?:\.\d+)?)(?!\.?\d)(?!\s?(?:[kmb]\b|万|亿|千|百万|thousand|million|billion))"
    r"(?:\s?(?P<post>元|块|人民币|rmb|cny|美元|美金|刀|usd|dollars?)(?![a-z]))?", re.I)


def _prices(text: str) -> list[tuple[float, str]]:
    """Every (amount, "CNY" | "USD") written as a price in `text`."""
    out = []
    for m in _PRICED.finditer(re.sub(r"(?<=\d),(?=\d{3})", "", text or "")):
        pre, post = (m.group("pre") or "").strip().lower(), (m.group("post") or "").lower()
        if pre:
            cur = "CNY" if pre in _CNY_MARKS else "USD" if pre in _USD_MARKS else None
        else:
            cur = "CNY" if post in _CNY_MARKS else "USD" if post in _USD_MARKS else None
        if cur:
            out.append((float(m.group("num")), cur))
    return out


def _docs(ev: dict[str, Any], max_items: int = 8, chars: int = 700) -> list[dict[str, str]]:
    """The source posts and search results the model was given (same cut as _raw / _lookup_text), one entry each,
    so an amount can be traced to the page it was written on."""
    docs = [{"site": str(it.get("source") or ""), "url": str(it.get("url") or ""),
             "text": f"{it.get('title') or ''}\n{(it.get('text') or '')[:chars]}"} for it in (ev.get("items") or [])[:max_items]]
    look = ev.get("lookup")
    for r in (look.get("results") or []) if isinstance(look, dict) else []:
        url = str(r.get("url") or "")
        docs.append({"site": "Google 搜索摘要" if r.get("site") == "网站不明" else str(r.get("site") or ""),
                     "url": "" if "google.com/goto" in url else url,  # Google's wrapped links do not open
                     "text": f"{r.get('title') or ''}\n{r.get('snippet') or ''}"})
    return docs


def price_source(amount: float, currency: str, docs: list[dict[str, Any]], hint: str = "") -> dict[str, Any] | None:
    """The piece of material in which `amount` is written as a price in `currency`, or None: only then is a cost
    item "sourced". Same idea as price_checked, but the whole number has to match, in the right currency.
    Of several, the one the model named (`hint`) wins."""
    hits = [d for d in docs if any(cur == currency and abs(v - amount) < 0.005 for v, cur in d.get("prices") or [])]
    want = _norm(hint)
    named = [d for d in hits if want and _norm(d.get("site") or "") and (_norm(d["site"]) in want or want in _norm(d["site"]))]
    return (named or hits or [None])[0]


def _amount(v: Any) -> float | None:
    """A plain non-negative number ("1,200" is fine; "约 20" or "$20" is not a number the model was asked for)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        v = re.sub(r"(?<=\d),(?=\d{3})", "", v.strip())
        if not re.fullmatch(r"\d+(?:\.\d+)?", v):
            return None
    elif not isinstance(v, (int, float)):
        return None
    x = float(v)
    return x if math.isfinite(x) and 0 <= x <= 10_000_000 else None


def _sum_items(items: list[dict[str, Any]]) -> tuple[int, int, int]:
    """(yuan in all, yuan of it that is an estimate, items without an amount) for some cost items."""
    priced = [c for c in items if isinstance(c.get("amount_cny"), (int, float))]
    return (int(sum(c["amount_cny"] for c in priced)), int(sum(c["amount_cny"] for c in priced if not c.get("sourced"))),
            len(items) - len(priced))


def _cost_items(raw: list[Any], docs: list[dict[str, Any]], rate: float, n_steps: int = 0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in raw[:MAX_COST_ITEMS]:
        if isinstance(c, str):
            c = {"item_zh": c}
        if not isinstance(c, dict):
            continue
        name = str(c.get("item_zh") or "").strip()[:80]
        step = _int(c.get("step"))  # which entry of 「下一步」 it is for; None when the model did not say (or 1 of 1)
        step = step if 1 <= step <= n_steps else 1 if n_steps == 1 else None
        amount, cur = _amount(c.get("amount")), _CURRENCIES.get(str(c.get("currency") or "").strip().lower())
        if amount == 0:
            continue  # nothing to pay
        if amount is None or cur is None:
            if name:  # named but not priced: listed, left out of the sum, and the sum is then a lower bound
                out.append({"step": step, "item_zh": name, "amount": None, "currency": None, "amount_cny": None,
                            "sourced": False, "source": "", "source_url": ""})
            continue
        hit = price_source(amount, cur, docs, str(c.get("source") or ""))
        out.append({"step": step, "item_zh": name or "没写明的开销", "amount": int(amount) if amount == int(amount) else round(amount, 2),
                    "currency": cur, "amount_cny": max(1, int(amount * (rate if cur == "USD" else 1) + 0.5)),
                    "sourced": hit is not None, "source": (hit or {}).get("site") or ("原始材料" if hit else ""),
                    "source_url": (hit or {}).get("url") or ""})
    return out


def _money(data: dict[str, Any], docs: list[dict[str, Any]], n_steps: int = 0) -> dict[str, Any]:
    """The money fields of a v3 brief. budget_cny is the sum of the priced items, in yuan (every entry of 「下一步」
    done); an empty list is an explicit 0; no list (or nothing in it with an amount) is unknown, stored as None —
    never as 0."""
    raw, rate = data.get("cost_items"), usd_cny()
    items = (_cost_items(raw, [d | {"prices": _prices(d["text"])} for d in docs], rate, n_steps)
             if isinstance(raw, list) else [])
    priced = [c for c in items if c["amount_cny"] is not None]
    unpriced = len(items) - len(priced)
    known = isinstance(raw, list) and (bool(priced) or not unpriced)
    if known and not items and _prices(str(data.get("cost_zh") or "")):
        known = False  # "nothing to pay" next to a sentence that names a price: the list was left out, not empty
    total, sourced = sum(c["amount_cny"] for c in priced), sum(c["amount_cny"] for c in priced if c["sourced"])
    return {"cost_items": items, "cost_items_unpriced": unpriced, "budget_basis": "items" if known else "unknown",
            "budget_cny": total if known else None, "budget_sourced_cny": sourced if known else None,
            "budget_estimated_cny": total - sourced if known else None, "usd_cny": rate}


def cost_text_checked(brief: dict[str, Any]) -> bool | None:
    """Is every price in the cost_zh sentence one of the listed cost items (or their sum)? None = it names no price.
    False on every v1 / v2 brief that names one: nothing there was ever checked."""
    said = _prices(str(brief.get("cost_zh") or ""))
    if not said:
        return None
    items = brief.get("cost_items") if isinstance(brief.get("cost_items"), list) else []
    known = [c.get(k) for c in items if isinstance(c, dict) for k in ("amount", "amount_cny")]
    if money_basis(brief) == "items":
        known.append(brief.get("budget_cny"))
    known = [float(x) for x in known if isinstance(x, (int, float)) and not isinstance(x, bool)]
    return all(any(abs(v - k) < 0.005 for k in known) for v, _ in said)


def shown(brief: dict[str, Any]) -> dict[str, Any]:
    """A stored brief of any version in the shape the API serves. Nothing is rewritten in the database.

    v1 / v2 briefs carry three totals the model made up, for a list of steps of its own that is no longer shown.
    Their budget_cny is kept but labelled a model estimate, with no items behind it; hours_per_week and
    days_to_first_test are dropped; no hours are given (see steps_of). v3 briefs get each entry's own cost."""
    b = {k: v for k, v in brief.items() if k not in ("hours_per_week", "days_to_first_test")}
    if steps_of(b):
        items = [c for c in b.get("cost_items") or [] if isinstance(c, dict)]
        costs = [_sum_items([c for c in items if c.get("step") == n]) for n in range(1, len(steps_of(b)) + 1)]
        b["first_steps"] = [s | {"cost_cny": c[0], "cost_estimated_cny": c[1], "cost_unpriced": c[2]}
                            for s, c in zip(steps_of(b), costs)]
    if b.get("budget_basis") not in ("items", "unknown"):
        money = None if brief.get("budget_cny") is None else _int(brief.get("budget_cny"))
        b |= {"cost_items": [], "cost_items_unpriced": 0, "budget_basis": "unknown" if money is None else "model_estimate",
              "budget_cny": money, "budget_sourced_cny": None if money is None else 0, "budget_estimated_cny": money}
    b["cost_zh_checked"] = cost_text_checked(b)
    b["time"] = first_test_time(b, None)
    return b


def for_user(brief: dict[str, Any] | None, profile: dict[str, Any] | None) -> dict[str, Any] | None:
    """The served brief with `time` worked out from this user's weekly hours."""
    return brief | {"time": first_test_time(brief, profile)} if brief else brief


def _step_hours(raw: Any, n_steps: int) -> list[int]:
    """Hours per entry of 「下一步」 from the model's step_hours ({"n": 2, "hours": 6}, or bare numbers in order).
    0 = not given."""
    out = [0] * n_steps
    for i, x in enumerate(raw if isinstance(raw, list) else [], 1):
        n, hours = (_int(x.get("n")), _int(x.get("hours"))) if isinstance(x, dict) else (i, 0 if isinstance(x, bool) else _int(x))
        if 1 <= n <= n_steps and not out[n - 1]:
            out[n - 1] = min(hours, 2000)
    return out


def _clean_brief(data: dict[str, Any], raw: str, docs: list[dict[str, str]] | None = None,
                 next_list: list[str] | tuple[str, ...] = ()) -> dict[str, Any] | None:
    """`raw` = the source posts (see _raw): a quote counts as verified only if it was copied from there.
    `docs` = the same material piece by piece (see _docs), so a cost item's amount can name the page it is on.
    `next_list` = the judgement's 「下一步」 the model was shown: copied into the brief word for word (never the
    model's rendering of it), with the model's hours. The judgement may be redone later; this copy stays."""
    need = ("summary_zh", "who_earns_zh")
    if not isinstance(data, dict) or not all(data.get(k) for k in need):
        return None
    text = lambda k: str(data.get(k) or "").strip()[:900]  # noqa: E731
    hay = _norm(raw)
    evidence, dropped = [], 0
    for e in (data.get("evidence") or [])[:4]:
        if isinstance(e, dict) and str(e.get("quote") or "").strip():
            q = str(e["quote"]).strip()[:400]
            # Only a quote found word for word in the source posts is evidence. On real leads about a third were
            # not: mostly the model quoting our own judge notes back. Those are counted, not shown.
            if len(_norm(q)) >= 6 and _norm(q) in hay:
                evidence.append({"quote": q, "source": str(e.get("source") or "")[:60],
                                 "note_zh": str(e.get("note_zh") or "")[:200], "verified": True})
            else:
                dropped += 1
    steps = [{"step_zh": s, "hours": h} for s, h in zip(next_list, _step_hours(data.get("step_hours"), len(next_list)))]
    skills = [s for s in (data.get("skills") or []) if s in SKILLS][:3]
    return {
        "summary_zh": text("summary_zh"), "who_earns_zh": text("who_earns_zh"), "evidence": evidence,
        "evidence_dropped": dropped,
        "cn_status_zh": text("cn_status_zh"), "price_zh": text("price_zh"), "first_steps": steps, "steps_basis": "judgement",
        "cn_hits_relevant": text("cn_hits_relevant") if text("cn_hits_relevant") in ("相关", "不相关") else "看不出",
        "cost_zh": text("cost_zh"),
        **_money(data, docs if docs is not None else [{"site": "", "url": "", "text": raw}], len(steps)),
        "skills": skills,
        "skill_labels": [SKILLS[s] for s in skills], "difficulty": min(3, max(1, _int(data.get("difficulty")) or 2)),
        "window_zh": text("window_zh"), "quit_if_zh": text("quit_if_zh"), "fit_zh": text("fit_zh"), "risk_zh": text("risk_zh"),
        "price_checked": price_checked(text("price_zh"), raw),
    }


def write_brief(ev: dict[str, Any]) -> dict[str, Any] | None:
    """One model call → cleaned brief, or None when the model is unavailable or the reply is unusable."""
    if not llm.configured():
        return None
    from .markets import loads_lenient
    todo = next_steps(ev.get("llm"))
    material = _material(ev) + "\n下一步清单（研判给的，共 %d 条；只给每一条估工时和要花的钱，不要改写）：\n" % len(todo) + (
        "\n".join(f"{n}. {s}" for n, s in enumerate(todo, 1)) or "（研判没有给下一步）")
    try:
        raw = llm._call(material, system=BRIEF_SYSTEM, max_tokens=2600, model=os.environ.get("FS_BRIEF_MODEL") or None)
    except Exception as e:
        log.warning("brief %s failed: %s: %s", ev.get("id"), type(e).__name__, str(e)[:160])
        return None
    # quotes and prices may come from the source posts or from the search results, never from our own notes
    brief = _clean_brief(loads_lenient(raw) or {}, _raw(ev) + "\n" + _lookup_text(ev.get("lookup")), _docs(ev), todo)
    if brief is None:
        log.warning("brief %s: unusable reply (%d chars)", ev.get("id"), len(raw or ""))
        return None
    brief["model"] = os.environ.get("FS_BRIEF_MODEL") or os.environ.get("FS_LLM_MODEL", "")
    look = ev.get("lookup")
    if isinstance(look, dict):
        # the snippets are kept too: a later rewrite can read them again instead of paying for the same search
        brief["lookup"] = {"queries": look.get("queries") or [],
                           "sources": [{k: r.get(k) for k in ("title", "url", "site", "via", "snippet")}
                                       for r in look.get("results") or []]}
    return brief


def write_tool(ev: dict[str, Any], brief: dict[str, Any] | None, kind: str) -> str | None:
    if kind not in TOOL_SYSTEMS or not llm.configured():
        return None
    material = _material(ev, max_items=4, chars=400)
    if brief:
        material += ("\n项目简报：" + brief.get("summary_zh", "") + "\n第一步：" + "；".join(s["step_zh"] for s in brief.get("first_steps") or [])
                     + "\n风险：" + brief.get("risk_zh", ""))
    try:
        out = llm._call(material, system=TOOL_SYSTEMS[kind], max_tokens=1400)
    except Exception as e:
        log.warning("tool %s/%s failed: %s: %s", ev.get("id"), kind, type(e).__name__, str(e)[:160])
        return None
    out = re.sub(r"^```\w*\n|\n```$", "", (out or "").strip())
    return out[:4000] or None


# ───────────────────────── storage ─────────────────────────

class Launch:
    def __init__(self, store: Store | sqlite3.Connection):
        self.conn = store.conn if isinstance(store, Store) else store
        self.store = store if isinstance(store, Store) else None  # look-up budgets need the Store
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # profile
    def profile(self, user: dict[str, Any] | None) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM launch_profiles WHERE user_id=?", (_uid(user),)).fetchone()
        if not r:
            return None
        return {"skills": json.loads(r["skills"]), "hours_per_week": r["hours_per_week"], "budget_cny": r["budget_cny"],
                "updated_at": r["updated_at"]}

    def save_profile(self, user: dict[str, Any] | None, skills: Any, hours_per_week: Any, budget_cny: Any) -> dict[str, Any]:
        if not isinstance(skills, list):
            raise LaunchError("技能要选一个列表")
        skills = [s for s in dict.fromkeys(str(x) for x in skills) if s in SKILLS]
        hours, money = min(_int(hours_per_week), 100), min(_int(budget_cny), 10_000_000)
        with self.conn:
            self.conn.execute(
                "INSERT INTO launch_profiles (user_id, skills, hours_per_week, budget_cny, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET skills=excluded.skills, hours_per_week=excluded.hours_per_week, "
                "budget_cny=excluded.budget_cny, updated_at=excluded.updated_at",
                (_uid(user), json.dumps(skills), hours, money, _iso()))
        return self.profile(user)  # type: ignore[return-value]

    # briefs
    def brief(self, event_id: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT data, created_at FROM launch_briefs WHERE event_id=? AND v>=?",
                              (event_id, BRIEF_SHOWN_FROM)).fetchone()
        return shown(json.loads(r["data"]) | {"created_at": r["created_at"]}) if r else None

    def briefs(self, event_ids: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(event_ids), 400):
            chunk = event_ids[i:i + 400]
            for r in self.conn.execute(
                    f"SELECT event_id, data, created_at FROM launch_briefs WHERE v>=? AND event_id IN ({','.join('?' * len(chunk))})",
                    (BRIEF_SHOWN_FROM, *chunk)):
                out[r["event_id"]] = shown(json.loads(r["data"]) | {"created_at": r["created_at"]})
        return out

    def save_brief(self, event_id: str, brief: dict[str, Any], n_items: int) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO launch_briefs (event_id, data, n_items, v, created_at) VALUES (?,?,?,?,?)",
                              (event_id, json.dumps(brief, ensure_ascii=False), n_items, BRIEF_VERSION, _iso()))

    def ensure_brief(self, ev: dict[str, Any]) -> dict[str, Any]:
        """The stored brief, or a freshly written one. Raises LaunchError when it cannot or must not be written."""
        reason = blocked_reason(ev)
        if reason:
            raise LaunchError(reason, 409)
        got = self.brief(ev["id"])
        if got:
            return got
        if not (ev.get("llm") or {}).get("one_liner_zh"):
            raise LaunchError("这条线索还没经过研判，暂时写不了简报", 409)
        a = {"serper": min(2, lookup.budget_left(self.store, "serper")), "tavily": min(1, lookup.budget_left(self.store, "tavily"))}
        ev = with_text(self.conn, ev) | {"trend": lookup.get_trend(self.store, ev["id"]) if self.store else None}
        if a["serper"] or a["tavily"]:
            ev["lookup"] = lookup.search_for_brief(ev.get("llm") or {}, a)
            for k, n in ((ev["lookup"] or {}).get("calls") or {}).items():
                lookup.record(self.store, k, n)
        brief = write_brief(ev)
        if brief is None:
            raise LaunchError("简报生成失败，稍后再试", 502)
        self.save_brief(ev["id"], brief, len(ev.get("items") or []))
        return self.brief(ev["id"])  # type: ignore[return-value]

    # reviews
    def reviews(self, event_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT day, ts, data FROM launch_reviews WHERE event_id=? ORDER BY day", (event_id,))
        return [{"day": r["day"], "ts": r["ts"]} | json.loads(r["data"]) for r in rows]

    def latest_review(self, event_id: str) -> dict[str, Any] | None:
        got = self.reviews(event_id)
        return got[-1] if got else None

    def save_review(self, event_id: str, day: int, data: dict[str, Any], ts: datetime | None = None) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO launch_reviews (event_id, day, ts, data) VALUES (?,?,?,?)",
                              (event_id, day, _iso(ts), json.dumps(data, ensure_ascii=False)))

    # projects
    def _project(self, r: sqlite3.Row, es: Any = None) -> dict[str, Any]:
        p = {k: r[k] for k in ("id", "event_id", "title", "status", "note", "income_cny", "score_then", "created_at", "updated_at")}
        ev = es.get_event(r["event_id"]) if es is not None else None
        review = self.latest_review(r["event_id"])
        p["event_exists"] = ev is not None
        p["score_now"] = ev["score"] if ev else None
        p["latest_review"] = review
        p["stage"] = lead_stage(self, ev) if ev else None
        return p

    def projects(self, user: dict[str, Any] | None, es: Any = None) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM launch_projects WHERE user_id=? ORDER BY updated_at DESC", (_uid(user),))
        return [self._project(r, es) for r in rows.fetchall()]

    def project_for(self, user: dict[str, Any] | None, event_id: str, es: Any = None) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM launch_projects WHERE user_id=? AND event_id=?", (_uid(user), event_id)).fetchone()
        return self._project(r, es) if r else None

    def add_project(self, user: dict[str, Any] | None, ev: dict[str, Any], es: Any = None, limit: int = 200) -> dict[str, Any]:
        if (ev.get("board") or "tech") != "tech":
            raise LaunchError("只有科技应用板块的线索可以加入项目")
        n = self.conn.execute("SELECT COUNT(*) FROM launch_projects WHERE user_id=?", (_uid(user),)).fetchone()[0]
        if n >= limit:
            raise LaunchError(f"项目太多了（上限 {limit} 个），先清理一些再加")
        title = ((ev.get("llm") or {}).get("headline_zh") or ev.get("title_zh") or ev.get("title") or "")[:200]
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO launch_projects (user_id, event_id, title, score_then, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (_uid(user), ev["id"], title, ev.get("score"), _iso(), _iso()))
        return self.project_for(user, ev["id"], es)  # type: ignore[return-value]

    def update_project(self, user: dict[str, Any] | None, pid: int, es: Any = None, **f: Any) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM launch_projects WHERE id=? AND user_id=?", (pid, _uid(user))).fetchone()
        if not r:
            raise LaunchError("项目不存在", 404)
        sets, args = [], []
        if "status" in f:
            if f["status"] not in STATUSES:
                raise LaunchError("状态不对")
            sets.append("status=?"); args.append(f["status"])
        if "note" in f:
            sets.append("note=?"); args.append(str(f["note"] or "")[:4000])
        if "income_cny" in f:
            v = f["income_cny"]
            sets.append("income_cny=?"); args.append(None if v in (None, "") else min(_int(v), 100_000_000))
        if sets:
            with self.conn:
                self.conn.execute(f"UPDATE launch_projects SET {', '.join(sets)}, updated_at=? WHERE id=?", (*args, _iso(), pid))
        r = self.conn.execute("SELECT * FROM launch_projects WHERE id=?", (pid,)).fetchone()
        return self._project(r, es)

    def remove_project(self, user: dict[str, Any] | None, pid: int) -> bool:
        with self.conn:
            cur = self.conn.execute("DELETE FROM launch_projects WHERE id=? AND user_id=?", (pid, _uid(user)))
        return cur.rowcount > 0

    def saved_counts(self, event_ids: list[str]) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for i in range(0, len(event_ids), 400):
            chunk = event_ids[i:i + 400]
            for r in self.conn.execute(
                    "SELECT event_id, COUNT(*) n, SUM(status='won') won FROM launch_projects "
                    f"WHERE event_id IN ({','.join('?' * len(chunk))}) GROUP BY event_id", chunk):
                out[r["event_id"]] = {"saved": r["n"], "won": r["won"] or 0}
        return out

    # tools
    def tools(self, user: dict[str, Any] | None, event_id: str) -> dict[str, dict[str, str]]:
        rows = self.conn.execute("SELECT kind, text, created_at FROM launch_tools WHERE user_id=? AND event_id=?",
                                 (_uid(user), event_id))
        return {r["kind"]: {"text": r["text"], "created_at": r["created_at"]} for r in rows}

    def tools_today(self, user: dict[str, Any] | None) -> int:
        day = _iso()[:10]
        return self.conn.execute("SELECT COUNT(*) FROM launch_tools WHERE user_id=? AND created_at >= ?",
                                 (_uid(user), day)).fetchone()[0]

    def make_tool(self, user: dict[str, Any] | None, ev: dict[str, Any], kind: str) -> dict[str, str]:
        if kind not in TOOL_SYSTEMS:
            raise LaunchError("不认识的工具类型")
        reason = blocked_reason(ev)
        if reason:
            raise LaunchError(reason, 409)
        text = write_tool(with_text(self.conn, ev, max_items=4), self.brief(ev["id"]), kind)
        if not text:
            raise LaunchError("生成失败，稍后再试", 502)
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO launch_tools (user_id, event_id, kind, text, created_at) VALUES (?,?,?,?,?)",
                              (_uid(user), ev["id"], kind, text, _iso()))
        return {"kind": kind, "text": text, "created_at": self.tools(user, ev["id"])[kind]["created_at"]}


# ───────────────────────── assembled views ─────────────────────────

def _grew(review: dict[str, Any]) -> int | None:
    then, now = (review.get("then") or {}).get("v2ex_total"), (review.get("now") or {}).get("v2ex_total")
    return now - then if then is not None and now is not None else None


def lead_stage(lx: Launch, ev: dict[str, Any]) -> dict[str, str]:
    """Stage from everything known about one lead: verdict, the latest look-back count, the brief's read of the hits."""
    review = lx.latest_review(ev["id"]) or {}
    return stage(ev.get("llm"), (review.get("now") or {}).get("v2ex_total"),
                 (lx.brief(ev["id"]) or {}).get("cn_hits_relevant"), _grew(review), (review.get("now") or {}).get("web_hits"))


def event_brief(ev: dict[str, Any]) -> dict[str, Any]:
    v = ev.get("llm") or {}
    # 「下一步」: the judgement's own three ideas — the one action list of a lead. A v3 brief carries its own copy
    # of it with hours (first_steps); pages show that copy instead when there is one, never both.
    return {"id": ev["id"], "title": ev.get("title"), "headline": v.get("headline_zh") or ev.get("title_zh") or ev.get("title"),
            "score": ev.get("score"), "board": ev.get("board") or "tech", "first_seen": ev.get("first_seen"),
            "barrier_type": ev.get("barrier_type"), "one_liner_zh": v.get("one_liner_zh"), "claim_status": v.get("claim_status"),
            "next_steps": next_steps(v)}


def lead(lx: Launch, es: Any, ev: dict[str, Any], user: dict[str, Any] | None) -> dict[str, Any]:
    reason = blocked_reason(ev)
    profile = lx.profile(user)
    brief = None if reason else for_user(lx.brief(ev["id"]), profile)
    if brief and steps_of(brief):  # the judgement was redone since: the brief still shows the list it was costed against
        brief["steps_stale"] = [s.get("step_zh") for s in steps_of(brief)] != next_steps(ev.get("llm"))
    return {
        "event": event_brief(ev), "stage": lead_stage(lx, ev), "brief": brief,
        "brief_status": "blocked" if reason else "ready" if brief else "none", "blocked_reason": reason,
        "fit": fit(profile, brief), "project": lx.project_for(user, ev["id"], es),
        "reviews": lx.reviews(ev["id"]), "tools": lx.tools(user, ev["id"]), "tools_allowed": reason is None,
    }


def annotate(lx: Launch, events: list[dict[str, Any]], user: dict[str, Any] | None) -> None:
    """Add `stage` and `fit` to tech events in place (list endpoints)."""
    tech = [e for e in events if (e.get("board") or "tech") == "tech"]
    if not tech:
        return
    profile = lx.profile(user)
    briefs = lx.briefs([e["id"] for e in tech])
    latest: dict[str, tuple[int, int | None, int | None]] = {}  # event → (posts, growth, web pages) at the latest look-back
    for r in lx.conn.execute("SELECT r.event_id, r.data FROM launch_reviews r JOIN (SELECT event_id, MAX(day) d FROM "
                             "launch_reviews GROUP BY event_id) m ON m.event_id=r.event_id AND m.d=r.day"):
        data = json.loads(r["data"])
        total = (data.get("now") or {}).get("v2ex_total")
        if total is not None:
            latest[r["event_id"]] = (total, _grew(data), (data.get("now") or {}).get("web_hits"))
    for e in tech:
        b = briefs.get(e["id"])
        total, grew, web = latest.get(e["id"], (None, None, None))
        e["stage"] = stage(e.get("llm"), total, (b or {}).get("cn_hits_relevant"), grew, web) if e.get("llm") else None
        e["fit"] = fit(profile, b)


def picks(lx: Launch, es: Any, user: dict[str, Any] | None, days: int = 7, limit: int = 3, min_score: float = 50) -> list[dict[str, Any]]:
    """The few leads worth acting on this week: highest score, not blocked, not already crowded."""
    since = _iso(_now() - timedelta(days=days))
    out: list[dict[str, Any]] = []
    for ev in es.list_events(min_score=min_score, board="tech", limit=200):
        if ev.get("first_seen", "") < since or blocked_reason(ev):
            continue
        item = lead(lx, es, ev, user)
        if item["stage"]["key"] == "crowded":
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return out


VERDICTS = {"early": "窗口还开着", "selling": "已有人跟进", "crowded": "已经拥挤", "unknown": "看不出来"}


def track(lx: Launch, es: Any, limit: int = 50) -> dict[str, Any]:
    """The record: every lead we looked at again, then vs now."""
    rows = lx.conn.execute(
        "SELECT r.event_id, r.day, r.ts, r.data FROM launch_reviews r "
        "JOIN (SELECT event_id, MAX(day) d FROM launch_reviews GROUP BY event_id) m ON m.event_id=r.event_id AND m.d=r.day "
        "ORDER BY r.ts DESC LIMIT ?", (limit,)).fetchall()
    counts = lx.saved_counts([r["event_id"] for r in rows])
    out = []
    for r in rows:
        ev = es.get_event(r["event_id"])
        data = json.loads(r["data"])
        out.append({"event_id": r["event_id"], "title": data.get("title") or (event_brief(ev)["headline"] if ev else r["event_id"]),
                    "first_seen": data.get("first_seen"), "score": data.get("score"), "day": r["day"], "ts": r["ts"],
                    "then": data.get("then"), "now": data.get("now"), "verdict": data.get("verdict"),
                    **counts.get(r["event_id"], {"saved": 0, "won": 0})})
    keys = [next((k for k, v in VERDICTS.items() if v == x["verdict"]), "unknown") for x in out]
    return {"summary": {"reviewed": len(out), "still_open": keys.count("early"), "followed": keys.count("selling"),
                        "crowded": keys.count("crowded"),
                        # looked at once, nothing earlier to compare with yet
                        "baseline_only": sum(1 for x in out if x["verdict"] == BASELINE_ONLY)}, "rows": out}


# ───────────────────────── pipeline jobs ─────────────────────────

def rewrite_below() -> int:
    """Stored briefs below this version are due for a rewrite: BRIEF_REWRITE_BELOW, or FS_BRIEF_REWRITE_BELOW."""
    try:
        v = int(os.environ.get("FS_BRIEF_REWRITE_BELOW") or BRIEF_REWRITE_BELOW)
    except ValueError:
        v = BRIEF_REWRITE_BELOW
    return max(1, min(BRIEF_VERSION, v))


def _stored_lookup(data: str) -> dict[str, Any] | None:
    """The search results kept inside a stored brief (v3 on: with snippets), as look-up results that cost no call."""
    try:
        look = json.loads(data).get("lookup")
    except (ValueError, AttributeError):
        return None
    rows = [r for r in (look.get("sources") or []) if isinstance(r, dict) and r.get("snippet")] if isinstance(look, dict) else []
    return {"queries": look.get("queries") or [], "results": rows, "calls": {}} if rows else None


def write_due_briefs(store: Store, es: Any, min_score: float, limit: int = 30) -> int:
    """Briefs for every tech lead at or above the candidate line that does not have one yet, and a rewrite of
    every brief that fell behind its lead — whatever the lead scores now (parallel calls).

    Behind = written by an older BRIEF_VERSION (see BRIEF_REWRITE_BELOW), or costed against a 「下一步」 the
    judgement has replaced since: a lead is judged again when it gains posts or the judge changes, and the
    brief's hours and money belong to the list it copied then."""
    if not llm.configured():
        return 0
    lx = Launch(store)
    below = rewrite_below()
    listed = {ev["id"]: ev for ev in es.list_events(min_score=min_score, board="tech", limit=300)}
    have: set[str] = set()                       # good enough to keep
    older: dict[str, dict[str, Any] | None] = {}  # due for a rewrite → the search results the old brief kept, if any
    behind: set[str] = set()                     # current version, but the list it was costed against is gone
    for eid, data, v in lx.conn.execute("SELECT event_id, data, v FROM launch_briefs").fetchall():
        ev = listed.get(eid) or es.get_event(eid)
        if ev is None:
            continue
        try:
            steps = [s.get("step_zh") for s in steps_of(json.loads(data))]
        except ValueError:
            steps = []
        stale = bool(steps) and steps != next_steps(ev.get("llm"))
        if v >= below and not stale:
            have.add(eid)
            continue
        older[eid] = _stored_lookup(data)
        if v >= below:
            behind.add(eid)
        if (ev.get("board") or "tech") == "tech":
            listed.setdefault(eid, ev)           # a brief below the line is still shown on its lead's page
    todo = [with_text(lx.conn, ev) for ev in listed.values()
            if ev["id"] not in have and not blocked_reason(ev) and (ev.get("llm") or {}).get("one_liner_zh")]
    # New leads first, then briefs whose list changed, then old versions. A rewrite that has to search again
    # waits while the day's search budget is used up (without the look-up it would just repeat the old brief).
    todo = sorted(todo, key=lambda ev: (ev["id"] in older) + (ev["id"] in older and ev["id"] not in behind))
    # Budgets are read and written here (main thread); the look-ups and model calls run in parallel.
    left = {"serper": lookup.budget_left(store, "serper"), "tavily": lookup.budget_left(store, "tavily")}
    allow: dict[str, dict[str, int]] = {}
    picked = []
    for ev in todo:
        if len(picked) >= limit:
            break
        kept = older.get(ev["id"])  # search results the old brief already paid for: read again, nothing is searched
        if ev["id"] in older and not kept and left["serper"] <= 0:
            continue
        ev["trend"] = lookup.get_trend(store, ev["id"])
        ev["lookup"] = kept
        a = {"serper": 0, "tavily": 0} if kept else {"serper": min(2, left["serper"]), "tavily": min(1, left["tavily"])}
        left = {k: left[k] - a[k] for k in left}  # reserved up front; unused tavily calls are simply not spent
        allow[ev["id"]] = a
        picked.append(ev)
    todo = picked

    def one(ev: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, int]]:
        a = allow[ev["id"]]
        if a["serper"] or a["tavily"]:
            ev["lookup"] = lookup.search_for_brief(ev.get("llm") or {}, a)
        return write_brief(ev), (ev.get("lookup") or {}).get("calls") or {}

    done = 0
    used = {"serper": 0, "tavily": 0}
    for ev, (brief, calls) in zip(todo, llm.pmap(one, todo)):
        for k in used:
            used[k] += calls.get(k, 0)
        if brief:
            lx.save_brief(ev["id"], brief, len(ev.get("items") or []))
            done += 1
    for k, n in used.items():
        lookup.record(store, k, n)
    return done


def run_due_reviews(store: Store, es: Any, min_score: float, now: datetime | None = None, limit: int = 8,
                    checker: Any = None) -> int:
    """Look again at leads that turned 3 / 7 / 30 days old: is the Chinese side moving? One V2EX search each."""
    from . import zh_check
    checker = checker or zh_check.check
    now = now or _now()
    lx = Launch(store)
    wanted = {r[0] for r in lx.conn.execute("SELECT DISTINCT event_id FROM launch_projects")}
    wanted |= {r[0] for r in lx.conn.execute("SELECT DISTINCT event_id FROM cards WHERE lens NOT IN ('stocks','crypto','cn')")}
    wanted |= {r[0] for r in lx.conn.execute("SELECT id FROM events WHERE board='tech' AND merged_into IS NULL AND score >= ?", (min_score,))}
    done_days: dict[str, set[int]] = {}
    for r in lx.conn.execute("SELECT event_id, day FROM launch_reviews"):
        done_days.setdefault(r[0], set()).add(r[1])
    done = 0
    for eid in sorted(wanted):
        if done >= limit:
            break
        ev = es.get_event(eid)
        if not ev or (ev.get("board") or "tech") != "tech" or not ev.get("llm"):
            continue
        try:
            age = (now - datetime.fromisoformat(ev["first_seen"])).total_seconds() / 86400
        except (ValueError, TypeError):
            continue
        reached = [d for d in CHECKPOINTS if age >= d]
        # Only the latest checkpoint a lead has reached: one found late does not get its earlier ones backfilled.
        if not reached or max(reached) in done_days.get(eid, set()):
            continue
        day = max(reached)
        v = ev["llm"]
        # The first measurement is the baseline, and a later look searches the SAME term: zh_check.check picks
        # whichever of several terms has the most hits, so two free searches often compare different words
        # (seen on real leads: "3 → 57 posts in three days", which was just a different term winning).
        base = _baseline(v, lx.reviews(eid))
        wbase = _web_baseline(v, lx.reviews(eid))
        terms = [base["term"]] if base else (v.get("zh_search_terms") or [str(ev.get("title") or "")[:40]])
        res = checker(terms, store=store, web_term=wbase["term"] if wbase else None)
        done += 1
        if res is None:
            continue  # search unavailable: try again next run
        comparable = bool(base) and res.get("term") == base["term"] and res.get("total") is not None
        then_total = base["total"] if comparable else None
        rel = (lx.brief(eid) or {}).get("cn_hits_relevant")  # judged on the earlier hits; the new ones are not re-read
        grew = res["total"] - then_total if comparable and then_total is not None else None
        web = res.get("web") if isinstance(res.get("web"), dict) else None
        web_cmp = bool(wbase) and bool(web) and web.get("term") == wbase["term"]
        now_stage = stage(v, res.get("total"), rel, grew, web["hits"] if web else None)
        lx.save_review(eid, day, {
            "title": event_brief(ev)["headline"], "first_seen": ev.get("first_seen"), "score": ev.get("score"),
            "term": res.get("term"), "comparable": comparable, "grew": grew,
            "then": {"v2ex_total": then_total, "stage": stage(v, then_total, rel, None, wbase["hits"] if web_cmp else None)["label"] if comparable else None,
                     "web_hits": wbase["hits"] if web_cmp else None},
            "now": {"v2ex_total": res.get("total"), "stage": now_stage["label"], "web_hits": web["hits"] if web else None},
            "web_term": web.get("term") if web else None,
            "web_examples": (web.get("examples") or [])[:2] if web else [],
            # Without an earlier count for the same term there is nothing to compare yet: this look is the baseline.
            "verdict": VERDICTS[now_stage["key"]] if comparable else BASELINE_ONLY,
            "examples": (res.get("examples") or [])[:2],
        }, ts=now)
    return done


BASELINE_ONLY = "先记下基准"


def _web_baseline(verdict: dict[str, Any], reviews: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first 博查 count for this lead and its term, so a look-back searches the same words."""
    web = (verdict.get("zh_check") or {}).get("web") if isinstance(verdict.get("zh_check"), dict) else None
    if isinstance(web, dict) and web.get("term") and web.get("hits") is not None:
        return {"term": web["term"], "hits": int(web["hits"])}
    for r in reviews:
        hits = (r.get("now") or {}).get("web_hits")
        if r.get("web_term") and hits is not None:
            return {"term": r["web_term"], "hits": int(hits)}
    return None


def _baseline(verdict: dict[str, Any], reviews: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The earliest post count we have for this lead and the exact term it was searched with."""
    zh = verdict.get("zh_check")
    if isinstance(zh, dict) and zh.get("term") and zh.get("total") is not None:
        return {"term": zh["term"], "total": int(zh["total"])}
    for r in reviews:  # ordered by day: the first look-back that got a count
        total = (r.get("now") or {}).get("v2ex_total")
        if r.get("term") and total is not None:
            return {"term": r["term"], "total": int(total)}
    return None
