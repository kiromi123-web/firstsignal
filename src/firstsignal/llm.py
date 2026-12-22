"""Optional LLM triage + enrichment (OpenAI-compatible or Anthropic Messages API).

Env:
  FS_LLM_BASE_URL  e.g. https://openrouter.ai/api/v1  |  https://api.deepseek.com/v1  |  https://api.anthropic.com
  FS_LLM_API_KEY, FS_LLM_MODEL
  FS_LLM_FORMAT    openai (default) | anthropic   (auto: "anthropic" if the base URL mentions it)
  FS_LLM_CONCURRENCY  parallel judge calls per run (default 32)
  FS_LLM_RETRIES      extra attempts on 429 / 5xx / network errors (default 3)
  FS_LLM_REASONING    on → let a reasoning model think (OpenRouter only). Default off: the judge prompts
                      were tuned with reasoning disabled, and thinking tokens eat the max_tokens budget.
"""

from __future__ import annotations

import difflib
import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

import httpx

from .models import Event, ScoreBreakdown

log = logging.getLogger("firstsignal.llm")

VERDICT_VERSION = 10  # bump when the prompt/fields change → cached verdicts get re-judged
FIELDS = ("one_liner_zh", "barrier_desc_zh", "bridge_ideas_zh", "risk_zh")
# v7 (2026-12-20): the judge only fills in facts (checks.kind / paid / stage / copyable / heat / gap / cn_supply /
# red_line / strength) and rubric_score() turns them into the opportunity score. v6 asked DeepSeek Flash for the
# number itself against a banded table with worked examples: it copied the examples' numbers (8/10/12/18/22/28/
# 30/38/42/52/55 held 97% of 1969 verdicts), never went past the "self-reported revenue ≤ 65" band and put
# 代充 ads (55) above indie products with revenue (48–50). Kept as a text file so the wording ships byte-for-byte.
# v9 (2026-12-20): on top of the rubric the judge may add or take off up to ADJUST_MAX points (adjust +
# adjust_reason) for what the table does not cover; see apply_adjust(). Vendor ban themes are 需求吐槽.
# v10 (2026-12-20): no red lines in the score. 红线 is no longer a kind (it scored 0), red_line is a tag on the
# card (it took 4 off), 代充卖号 is scored on its facts like any offering (it had a fixed 「国内同类很多」 -14 and
# could not get a plus adjust). The 「下一步」 text and the how-to brief gate (launch.blocked_reason) still read it.
SYSTEM = (Path(__file__).parent / "prompts" / "barrier_gap.txt").read_text(encoding="utf-8").strip()
JUDGE_MAX_TOKENS = 1800

RETRY_WAIT = 1.5  # seconds, doubled per attempt (tests set it to 0)
_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}
_client: httpx.Client | None = None
_client_lock = threading.Lock()
REQUESTS = [0]  # HTTP requests sent to the model API by this process, retries included (backfills report it)
_requests_lock = threading.Lock()

T = TypeVar("T")
R = TypeVar("R")


def configured() -> bool:
    return all(os.environ.get(k) for k in ("FS_LLM_BASE_URL", "FS_LLM_API_KEY", "FS_LLM_MODEL"))


def api_format() -> str:
    fmt = os.environ.get("FS_LLM_FORMAT", "").strip().lower()
    if fmt in ("openai", "anthropic"):
        return fmt
    return "anthropic" if "anthropic" in os.environ.get("FS_LLM_BASE_URL", "").lower() else "openai"


def concurrency() -> int:
    try:
        return max(1, int(os.environ.get("FS_LLM_CONCURRENCY", "32")))
    except ValueError:
        return 32


def shared_client() -> httpx.Client:
    """One pooled client for every judge call (httpx.Client is thread-safe)."""
    global _client
    with _client_lock:
        if _client is None:
            n = concurrency() + 8
            _client = httpx.Client(timeout=120.0, limits=httpx.Limits(max_connections=n, max_keepalive_connections=n))
        return _client


def pmap(fn: Callable[[T], R], items: Iterable[T], workers: int | None = None) -> list[R]:
    """Run fn over items on a thread pool, results in input order. fn must not touch SQLite."""
    items = list(items)
    workers = min(workers or concurrency(), len(items))
    if workers <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fs-llm") as ex:
        return list(ex.map(fn, items))


def openrouter_extras(base_url: str) -> dict[str, Any]:
    """Request fields only OpenRouter understands: provider routing + reasoning switch."""
    if "openrouter.ai" not in base_url:
        return {}
    from .chat import openrouter_provider  # local import: chat pulls in the web stack
    extra: dict[str, Any] = {"provider": openrouter_provider()}
    if os.environ.get("FS_LLM_REASONING", "").strip().lower() not in ("1", "on", "true", "yes"):
        extra["reasoning"] = {"enabled": False}
    return extra


THEME_DAYS_TEXT = "7 天"
# 「ChatGPT 封号/风控收紧」 and 「Gemini 封号」 were judged 代充卖号 now and then (a few 代充 ads ride along in the
# posts), 「Claude 封号」 需求吐槽: a ban wave is demand. Said in the prompt, and rubric_score() holds it (ctx theme).
BAN_THEME_HINT = ("这个主题按程序归类是「封号/风控收紧」：讲的是用户被封号、被风控、找替代带来的需求。kind 填「需求吐槽」，"
                  "不要因为里面夹着几条代充、卖号广告就填「代充卖号」。")
TOPIC_SAMPLE = 8  # posts a topic's judge reads, spread over its sources


def sample_items(items: list, n: int) -> list:
    """Up to `n` posts, round-robin over sources (biggest first), skipping posts whose title starts like one
    already taken. A topic's first five posts were often the same 代充 reply pasted under five tweets
    (topic:grok, 69 posts: 「这家中转站号池很大…」 ×5), so the judge took a vendor launch for an ad."""
    by_src: dict[str, list] = {}
    for it in items:
        by_src.setdefault(it.source, []).append(it)
    # original posts before replies ("@someone …"): replies under a vendor's tweet are where the 代充 ads sit
    queues = [sorted(q, key=lambda it: (it.title or "").startswith("@")) for q in sorted(by_src.values(), key=len, reverse=True)]
    out, seen = [], set()
    while len(out) < n and any(queues):
        for q in queues:
            while q:
                it = q.pop(0)
                key = re.sub(r"^(@\w+\s*)+", "", it.title or "").strip()[:16].lower()
                if key in seen:
                    continue
                seen.add(key)
                out.append(it)
                break
            if len(out) >= n:
                break
    return out


def _judged_items(event: Event) -> tuple[list, int]:
    """The posts the judge reads, and how much of each post's text it gets."""
    if (event.meta or {}).get("theme"):
        # a theme spans days of posts about one vendor: the newest show where the wave is now
        newest = sorted(event.items, key=lambda it: it.published_at, reverse=True)
        return sample_items(newest, TOPIC_SAMPLE), 350
    if event.canonical_key.startswith("topic:"):
        if (repo := (event.meta or {}).get("repo")):
            # a project topic (repo_topics.py): the repo's own entry first — it carries what the project is and
            # how fast it grows — then posts from across the sources
            own = [it for it in event.items if it.source == "github" and f"github.com/{repo}".lower() in it.url.lower()]
            rest = [it for it in event.items if it not in own]
            return own[-1:] + sample_items(rest, TOPIC_SAMPLE - len(own[-1:])), 350
        return sample_items(event.items, TOPIC_SAMPLE), 350
    return event.items[:5], 500


def material(event: Event) -> str:
    """What the judge read of the posts themselves (titles and text, not our rule reasons): a quote it gives as
    evidence has to be in here."""
    items, cut = _judged_items(event)
    return "\n".join([event.title] + [f"{it.title}\n{(it.text or '')[:cut]}" for it in items])


def _prompt(event: Event, breakdown: ScoreBreakdown) -> str:
    lines = [f"标题：{event.title}", f"规则判定门槛类型：{breakdown.barrier_type}"]
    topic = event.canonical_key.startswith("topic:")
    items, cut = _judged_items(event)
    if (event.meta or {}).get("theme"):
        lines.append(f"这是一个主题合集：近 {THEME_DAYS_TEXT} 内 {len(event.items)} 条帖子都在讲「{event.meta.get('name')}」，"
                     f"来自 {len({it.source for it in event.items})} 个信源；下面是最新的、来自不同信源的 {len(items)} 条。")
        if event.meta.get("theme") == "ban":
            lines.append(BAN_THEME_HINT)
    elif topic and (event.meta or {}).get("repo"):
        lines.append(f"这是一个开源项目的话题合集：GitHub 仓库 {event.meta['repo']} 建仓已久、近期涨星很快（第一条是仓库本身），"
                     f"其余是近 {THEME_DAYS_TEXT} 内各信源提到它的帖子，共 {len(event.items)} 条，下面抽了 {len(items)} 条。")
    elif topic:
        lines.append(f"（话题共 {len(event.items)} 条讨论，下面是从不同信源抽的 {len(items)} 条）")
    for it in items:
        lines.append(f"- [{it.source}/{it.layer}] {it.title} {it.url}{engagement(it)}\n  {(it.text or '')[:cut]}")
    # the 留置权 calculator got paid_quote 「证据：收入/付费信号 $2,000」: our own rule text, taken for the post's
    lines.append("规则评分理由（程序按关键词算的，不是原文，不能当 paid_quote / stage_quote 抄）：" + "；".join(breakdown.reasons))
    return "\n".join(lines)


# what a post's numbers say about its heat: compute.cheap (466 points, 221 comments on HN, no text) was judged
# 「热度一般」 because the judge saw only a title and a link
ENGAGEMENT = (("points", "分"), ("num_comments", "评论"), ("likes", "赞"), ("retweets", "转发"), ("stars", "星"),
              ("votes", "票"), ("comments", "评论"), ("replies", "回复"))


def engagement(item) -> str:
    """「（466 分 / 221 评论）」 from a post's metrics, or ''."""
    m = item.metrics or {}
    out, seen = [], set()
    for key, label in ENGAGEMENT:
        v = m.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 and label not in seen:
            out.append(f"{int(v)} {label}")
            seen.add(label)
    return f"（{' / '.join(out)}）" if out else ""


def _parse(content: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        from .markets import loads_lenient  # stray ASCII quotes inside Chinese text
        data = loads_lenient(content)
    if not isinstance(data, dict) or not all(k in data for k in FIELDS):
        return None
    if isinstance(data["bridge_ideas_zh"], str):
        data["bridge_ideas_zh"] = [data["bridge_ideas_zh"]]
    out = {k: data[k] for k in FIELDS}
    try:
        out["opportunity_score"] = max(0, min(100, int(float(data.get("opportunity_score")))))
    except (TypeError, ValueError):
        out["opportunity_score"] = None
    if isinstance(data.get("checks"), dict) and (rub := rubric_score(data["checks"], None, data)) is not None:
        out["opportunity_score"], out["score_parts"] = rub  # the facts decide, not a number the model picked
    out["barrier_type"] = data.get("barrier_type")
    for k in ("headline_zh", "claim_status", "what_zh"):
        out[k] = data.get(k)
    out["adjust"], out["adjust_reason"] = parse_adjust(data.get("adjust"), data.get("adjust_reason"))
    for k in ("zh_search_terms", "xianyu_keywords_zh"):
        v = data.get(k) or []
        out[k] = [v] if isinstance(v, str) else [str(x) for x in v][:4]
    if isinstance(data.get("checks"), dict):  # the model's fact checklist (paid / heat / gap / cn_supply / red_line)
        out["checks"] = {str(k): str(v)[:200] for k, v in list(data["checks"].items())[:16]}
    return out


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    try:
        return min(30.0, float(resp.headers.get("retry-after", "")))
    except ValueError:
        return RETRY_WAIT * (2 ** attempt)


def _post(client: httpx.Client, url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    """POST with retries on rate limits, server errors and network failures."""
    try:
        retries = max(0, int(os.environ.get("FS_LLM_RETRIES", "3")))
    except ValueError:
        retries = 3
    for attempt in range(retries + 1):
        with _requests_lock:
            REQUESTS[0] += 1
        try:
            resp = client.post(url, headers=headers, json=body)
        except httpx.TransportError:
            if attempt >= retries:
                raise
            time.sleep(RETRY_WAIT * (2 ** attempt))
            continue
        if resp.status_code in _RETRY_STATUS and attempt < retries:
            time.sleep(_retry_after(resp, attempt))
            continue
        resp.raise_for_status()
        data = resp.json()
        # OpenRouter reports upstream failures as HTTP 200 with an "error" object and no choices.
        if isinstance(data, dict) and data.get("error") and not data.get("choices") and not data.get("content"):
            if attempt < retries:
                time.sleep(RETRY_WAIT * (2 ** attempt))
                continue
            raise RuntimeError(f"LLM error: {json.dumps(data['error'], ensure_ascii=False)[:200]}")
        return data
    raise RuntimeError("LLM call failed")  # unreachable


def _call(user: str, client: httpx.Client | None = None, system: str | None = None, max_tokens: int = JUDGE_MAX_TOKENS,
          model: str | None = None) -> str:
    base = os.environ["FS_LLM_BASE_URL"].rstrip("/")
    key, model = os.environ["FS_LLM_API_KEY"], model or os.environ["FS_LLM_MODEL"]
    system = system or SYSTEM
    client = client or shared_client()
    if api_format() == "anthropic":
        url = base if base.endswith("/messages") else (base + ("/messages" if base.endswith("/v1") else "/v1/messages"))
        data = _post(client, url, {"x-api-key": key, "anthropic-version": "2023-06-01"},
                     {"model": model, "max_tokens": max_tokens, "system": system, "temperature": 0.2,
                      "messages": [{"role": "user", "content": user}]})
        return "".join(b.get("text", "") for b in data.get("content", []))
    data = _post(client, f"{base}/chat/completions", {"Authorization": f"Bearer {key}"},
                 {"model": model, "temperature": 0.2, "max_tokens": max_tokens, **openrouter_extras(base),
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    return data["choices"][0]["message"].get("content") or ""


def verified_revenue(items: list[Any]) -> dict[str, Any]:
    """What a payment provider says about the product (metrics of a trustmrr item) as rubric context:
    usd_30d, and fast=True when it is taking off. {} for every other lead. `items`: RawItems or stored dicts."""
    for it in items:
        src, m = (it.get("source"), it.get("metrics")) if isinstance(it, dict) else (it.source, it.metrics)
        if src != "trustmrr" or not isinstance(m, dict) or m.get("revenue_30d") is None:
            continue
        usd = float(m["revenue_30d"])
        out: dict[str, Any] = {"usd_30d": usd}
        seen = it.get("published_at") if isinstance(it, dict) else it.published_at
        try:
            age = (datetime.fromisoformat(str(seen)[:10]) - datetime.fromisoformat(str(m.get("founded")))).days
        except ValueError:
            age = None
        if usd >= FAST_MIN_USD and ((age is not None and age <= FAST_MAX_AGE_D)
                                    or float(m.get("growth_30d") or 0) >= FAST_MIN_GROWTH):
            out["fast"] = True
        return out
    return {}


def finalize(out: dict[str, Any], event: Event, posts: int | None = None, sources: int | None = None) -> None:
    """Check the judge's quotes against what it read and score the facts with the lead's size (in place).
    `posts` / `sources`: the whole lead's, when `event` holds only part of its posts (rescoring)."""
    checks = out.get("checks")
    if not isinstance(checks, dict):
        return
    mat = material(event)
    ctx: dict[str, Any] = {"posts": posts if posts is not None else len(event.items),
                           "sources": sources if sources is not None else len({it.source for it in event.items})}
    if (theme := (event.meta or {}).get("theme")):
        ctx["theme"] = theme
    for k in ("paid_quote", "stage_quote"):
        found = quote_found(checks.get(k), mat)
        ctx[f"{k}_ok"] = bool(found)  # no quote counts as not found
    ctx.update(verified_revenue(event.items))
    out["ctx"] = ctx
    if (rub := rubric_score(checks, ctx, out)) is not None:
        out["opportunity_score"], out["score_parts"] = rub
    elif str(checks.get("kind") or "").strip():  # a kind not on the list (「红线」 from habit): judged again next run
        out["opportunity_score"] = None


def enrich(event: Event, breakdown: ScoreBreakdown, client: httpx.Client | None = None,
           posts: int | None = None, sources: int | None = None) -> dict[str, Any] | None:
    """Return triage + enrichment dict, or None if unconfigured or on any failure."""
    if not configured():
        return None
    try:
        raw = _call(_prompt(event, breakdown), client)
    except Exception as e:
        log.warning("judge %s failed: %s: %s", event.id, type(e).__name__, str(e)[:160])
        return None
    try:
        out = _parse(raw)
    except Exception:
        out = None
    if out is None:
        log.warning("judge %s: unusable reply (%d chars): %r", event.id, len(raw), raw[:120])
        return None
    finalize(out, event, posts, sources)
    if isinstance(out.get("checks"), dict) and str(out["checks"].get("kind") or "").strip() and out.get("opportunity_score") is None:
        log.warning("judge %s: kind %r is not one of the rubric's", event.id, out["checks"].get("kind"))
        return None
    if isinstance(out.get("bridge_ideas_zh"), list):
        # the judge never looked anything up: a price in 「下一步」 that is not in what it read is made up
        out["bridge_ideas_zh"], cut = price_free(out["bridge_ideas_zh"], _prompt(event, breakdown))
        if cut:
            log.info("judge %s: took made-up amounts out of %d next step(s)", event.id, cut)
    return out


# ───────────── 「下一步」 carries no amount of money that is not in the material ─────────────
# The judge writes three next steps from a handful of posts. Whatever price it puts there ("定价 99-199 元",
# "收 500-2000 元/次") it did not look up; readers take it for a market price. An amount stays only if the same
# sum is written somewhere in the material ($50K in the post → 「5 万美元」 is fine).

_N = r"\d+(?:\.\d+)?"
_MAG = r"(?:\s?(?:[kKmMbB](?![A-Za-z])|千|万|百万|亿))?"
_SIGN = r"(?:US\$|[$¥￥])"
_SEP = r"\s?[-–—~～到至]\s?"
# ¥30-50 / $10K+ …  |  99-199 元 / 5 万美元 / 9.9 元 …
_MONEY = re.compile(
    rf"{_SIGN}\s?(?P<a>{_N})(?P<ma>{_MAG})(?:{_SEP}{_SIGN}?\s?(?P<b>{_N})(?P<mb>{_MAG}))?"
    rf"|(?P<c>{_N})(?P<mc>{_MAG})(?:{_SEP}(?P<d>{_N})(?P<md>{_MAG}))?\s?(?:元|块钱|块(?!链)|人民币|美元|美金|刀(?![具片]))")
# the same in the material, where it is mostly English: $1.2 million / 20 USD / 69k MRR. A bare number is not a
# price (dates, vote counts and our own rule scores are full of small numbers a made-up price could match by chance).
_WMAG = r"(thousand|million|billion|bn|[kmb](?![a-z])|千|万|百万|亿)"
_SRC_MONEY = re.compile(
    rf"{_SIGN}\s?(?P<a>{_N})\s?(?P<ma>{_WMAG})?"
    rf"|(?<![\d.])(?P<c>{_N})\s?(?P<mc>{_WMAG})?\s?(?:usd|dollars?|bucks|rmb|cny|yuan|mrr|arr)(?![a-z])", re.I)
_SCALE = {"k": 1e3, "thousand": 1e3, "千": 1e3, "万": 1e4, "m": 1e6, "million": 1e6, "百万": 1e6,
          "亿": 1e8, "b": 1e9, "bn": 1e9, "billion": 1e9}
# What goes out together with an amount. Only words that mean nothing without the number: 「收费」「服务费」「卖」
# stay ("按次收费", "收一次性服务费").
_PRICE_WORD = (r"(?:(?:单次服务|单次|单份|单集|买断制)?(?:定价|售价|报价|参考价|单价|价格)(?:低于|不超过|不高于|[为在约是])?"
               r"|以(?=\s?[\d¥￥$]))")
_PER = r"(?:次|月|年|天|周|小时|张|条|台|个|单|份|集|篇|套|人|度|位|期|节|GB|G)"
_UNIT_TAIL = (rf"(?:\s?人民币)?(?:\s?(?:/|每)\s?{_PER}|\s?(?:一次性买断|买断|一次|一单))?"
              r"(?:的价格|的订阅|区间|左右|上下)?")
# what a cut leaves behind: a bracket with next to nothing in it, or a pricing word with nothing after it
_HOLLOW = (r"[（(]\s*(?:/\s?\S{0,2}|[\s，,、；;]*|参考(?:市场|行业|同类服务|同类)(?:定价|价格|价)?"
           r"|[^（）()]*?(?:约|先收|如|比如|定价|参考价|月费|年费|区间))\s*[)）]")
_LOOSE_END = (r"(?:[，,、]?\s*(?:单集|单份|单次服务|单次|每单|每月|定价低于|定价|售价|单价|参考价|月费|年费|月订阅|买断|先收|以)"
              r"\s*(?=[，,；;。]|$)|[，,]\s*收费\s*$)")  # 「按台收费」 at the end is a whole phrase, 「…，收费」 is not
_DANGLING = re.compile(rf"{_HOLLOW}|{_LOOSE_END}|(?:月销|年销|月入|年入)以[上下内]|月收费(?:区间)?(?=测试)|价格(?=测试)|收取的|\s[，。；]")


def _values(m: re.Match[str]) -> list[float]:
    """The sums a matched amount stands for (both ends of a range; 「5-10 万」 scales both)."""
    g = m.groupdict()
    pairs = [(g["a"], g["ma"]), (g["b"], g["mb"])] if g["a"] else [(g["c"], g["mc"]), (g["d"], g["md"])]
    last = (pairs[1][1] or "").strip() if pairs[1][0] else ""
    out = []
    for num, mag in pairs:
        if num:
            mag = (mag or "").strip() or last
            out.append(float(num) * _SCALE.get(mag.lower(), 1.0))
    return out


def _material_sums(material: str) -> set[float]:
    """Every sum of money written in the material ($50K → 50000; 「99-199 元」 → 99 and 199)."""
    text = re.sub(r"(?<=\d),(?=\d{3})", "", material or "")
    sums = {round(v, 4) for m in _MONEY.finditer(text) for v in _values(m)}
    for m in _SRC_MONEY.finditer(text):
        num, mag = (m.group("a"), m.group("ma")) if m.group("a") else (m.group("c"), m.group("mc"))
        sums.add(round(float(num) * _SCALE.get((mag or "").lower(), 1.0), 4))
    return sums


def unsourced_amounts(text: str, material: str | set[float]) -> list[str]:
    """The amounts of money written in `text` that the material does not contain, as written."""
    sums = material if isinstance(material, set) else _material_sums(material)
    return [m.group(0) for m in _MONEY.finditer(text or "") if not all(round(v, 4) in sums for v in _values(m))]


def _tidy(idea: str) -> str:
    """Take out what a cut left hanging (see _DANGLING) and straighten the punctuation."""
    idea = re.sub(_HOLLOW, "", idea)
    idea = re.sub(r"(?:月销|年销|月入|年入)以[上下内]的?", "", idea)
    idea = re.sub(r"[，,]?\s*月收费(?:区间)?(?=测试)", "，", idea)
    idea = re.sub(r"价格(?=测试)", "", idea).replace("收取的", "收取")
    idea = re.sub(r"(?<=[（(]如)\s*或\s*", "", idea)  # 「（如 9.9 元/次或包月订阅）」 → 「（如包月订阅）」
    idea = re.sub(r"\s*[，,；;、]\s*(?=[)）。]|$)", "", idea)
    idea = re.sub(_LOOSE_END, "", idea)
    idea = re.sub(r"[（(]\s*[，,；;、]\s*", "（", idea)
    idea = re.sub(r"\s*[，,；;、]\s*(?=[)）。]|$)", "", idea)
    idea = re.sub(r"\s*[，,]\s*(?=[，,；;。])", "", idea)
    idea = re.sub(r"\s+(?=[，。；])", "", idea)
    return re.sub(r"\s{2,}", " ", idea).strip(" ，,；;、")


def price_free(ideas: list[Any], material: str) -> tuple[list[Any], int]:
    """`ideas` with every amount the material does not contain taken out; (ideas, how many were changed).
    By rule, no model call: the amount goes with the pricing word before it and the unit after it
    (「，定价 99-199 元/次」), then what is left hanging is tidied. The same input always gives the same output."""
    sums = _material_sums(material)
    out, changed = list(ideas), 0
    for i, idea in enumerate(ideas):
        bad = unsourced_amounts(idea, sums) if isinstance(idea, str) else []
        if not bad:
            continue
        changed += 1
        for amt in sorted(set(bad), key=len, reverse=True):
            idea = re.sub(rf"{_PRICE_WORD}?\s?{re.escape(amt)}{_UNIT_TAIL}", "", idea)
        idea = _tidy(idea)
        for amt in unsourced_amounts(idea, sums):  # a spelling the rule did not expect: the bare amount goes
            idea = _tidy(idea.replace(amt, ""))
        out[i] = idea
    return out, changed


_BARRIER_HINTS = (
    ("支付门槛", ("支付", "信用卡", "外卡", "境外卡", "付款", "订阅费")),
    ("访问门槛", ("访问", "地区", "不对中国", "不支持中国", "封锁", "邀请", "等候", "waitlist", "海外手机号", "梯子", "翻墙")),
    ("操作门槛", ("部署", "命令行", "技术门槛", "GPU", "英文界面", "自托管", "配置", "API Key")),
)


def infer_barrier(desc: str) -> str | None:
    """Infer a barrier type from the LLM's own description (used when it said 无 but described one)."""
    d = desc.strip()
    if d in ("", "无", "不适用") or d.startswith(("无门槛", "无跨境门槛", "无明显门槛", "不存在")):
        return None
    for label, words in _BARRIER_HINTS:
        if any(w.lower() in d.lower() for w in words):
            return label
    return None


# ───────────── the opportunity score, from the facts the judge filled in ─────────────
# Positioning (门槛差雷达): somebody overseas is paid for X, Chinese users can't get it or nobody does it in Chinese
# yet. Fresh beats big: a first sale is worth more than a $30M company, and a vendor launch is copied in China
# within a day — its only value is the demand heat. 代充 / 卖号 / 中转 offerings are scored on their facts like any
# other offering (sales, heat, Chinese demand, how crowded the Chinese supply really is): no topic is marked down
# for what it is about. Points per fact:
RUBRIC_BASE = {"独立产品赚钱": 50, "大厂发布": 36, "需求吐槽": 26, "新工具无收入": 24, "代充卖号": 24,
               "新闻其他": 10}
# 代充卖号 with sales in the material (a quote that is found) scores like 独立产品赚钱; an ad's price list is no sale
RUBRIC_PAID = {"已核实": 8, "自述": 4}
RUBRIC_STAGE = {"刚起步": 6, "已跑通": 2, "成熟公司": -10}
# a first sale is worth something when it is new and moving; two years and $900 is a product that did not work
RUBRIC_TRACTION = {"起量快": 10, "停滞": -24}
# Revenue read from the payment provider (TrustMRR), in USD over the last 30 days: (below, points). 「已核实」 says the
# money is real, not that there is enough of it: $120 a month scored 76, like $7,819. Only a deduction: big is late,
# so a large sum earns nothing extra. Self-reported sums are not touched (a first sale is worth reporting).
RUBRIC_VERIFIED_USD = ((200, -10), (500, -6))
FAST_MIN_USD = 1000   # verified 起量快: at least this much in 30 days, and …
FAST_MAX_AGE_D = 90   # … launched this recently, or
FAST_MIN_GROWTH = 100  # … at least doubled against the 30 days before (%)
RUBRIC_COPY = {"产品未公开": -28, "难照做": -10}  # products / tools only
RUBRIC_NOVELTY = {"新玩法": 6, "常见品类": -4}  # products / tools only
RUBRIC_HEAT = {"爆发": 6, "一般": 1, "冷": -6}  # vendor launches and demand posts: their value is the heat …
RUBRIC_HEAT_PRODUCT = {"爆发": 4, "一般": 1}  # … for a product a little buzz helps, a quiet first sale is fine
RUBRIC_CN_DEMAND = {"明显": 10, "少": 2, "没看到": -6}  # vendor launches and demand posts
RUBRIC_GAP_NONE = -14
RUBRIC_SUPPLY = {"没看到": 8, "很多": -14}
RUBRIC_SUPPLY_VENDOR = {"很多": -8}  # 代充 for every vendor product exists; only a crowded market counts
# a demand wave is worth more the more people say it: 「话题：Claude 封号/风控收紧」, 277 posts from many sources,
# scored 37 like a single complaint. Only 需求吐槽 with SCALE_MIN_POSTS+ posts; offerings (代充卖号 included) are
# scored on heat like products, a single post gets none.
SCALE_MIN_POSTS = 10
SCALE_POSTS_MAX = 16  # 3.5 × log2(posts / 5): 10 → 4, 20 → 7, 40 → 10, 80 → 14, 130+ → 16
SCALE_SOURCES_MAX = 8  # 2 per source beyond the second
# the rule score (freshness, velocity, barrier keywords, post count) only nudges a verdict
RULE_NUDGE_SLOPE = 0.15
RULE_NUDGE_MAX = 6.0


def _pick(value: Any, options) -> str | None:
    """The option a free-text answer starts with or names ("A 用不上" → "A", "自述（推文）" → "自述")."""
    v = str(value or "").strip()
    return next((o for o in options if v.startswith(o)), None) or next((o for o in options if o in v), None)


def _norm(text: str) -> str:
    """Lower case, letters and digits only (punctuation, spaces and thousands separators differ between copies)."""
    return re.sub(r"[\W_]+", "", (text or "").lower())


def _fragment_found(frag: str, mat: str) -> bool:
    if frag in mat:
        return True
    if len(frag) < 24:  # a short piece has to be exact (「afewpayingcustomers」 ≈ 「30payingcustomers」)
        return False
    # nearly verbatim: around the longest piece they share, at least QUOTE_FUZZ of the quote matches in order
    sm = difflib.SequenceMatcher(None, mat, frag, autojunk=False)
    m = sm.find_longest_match(0, len(mat), 0, len(frag))
    if m.size < 6:
        return False
    lo = max(0, m.a - m.b - len(frag) // 4)
    window = mat[lo:m.a - m.b + len(frag) + len(frag) // 4]
    hit = sum(b.size for b in difflib.SequenceMatcher(None, window, frag, autojunk=False).get_matching_blocks() if b.size >= 3)
    # the numbers are the evidence: every one has to be in the text as written ($118.8k ≠ $489.6k)
    return hit >= QUOTE_FUZZ * len(frag) and all(n in mat for n in re.findall(r"\d+", frag))


QUOTE_FUZZ = 0.7  # share of a long piece that has to match in order (Ethan Quinn: text cut off mid-sentence, the rest is the title)
QUOTE_COVER = 0.6  # share of the quote (by length) whose pieces are found


def quote_found(quote: Any, text: str) -> bool | None:
    """Is `quote` in `text` (verbatim, give or take punctuation, spacing and a slip of a word)? None = no quote given.
    The judge appends its own comment (「…（作者自述）」) and splices sentences with 「...」: the comment goes, the
    quote is cut into sentences, and most of it (by length) has to be found."""
    q = str(quote or "").strip().strip("「」『』\"'“”‘’")
    q = re.sub(r"\s*[（(][^（）()]*[)）]\s*$", "", q).strip()
    if not q or q in ("无", "不适用", "不知道", "none", "None", "N/A"):
        return None
    pieces = [f for f in (_norm(x) for x in re.split(r"…+|\.{3,}|」\s*「|(?<=[。！？!?])|(?<=[A-Za-z0-9%)])\.\s", q)) if f]
    if not pieces:
        return None
    mat = _norm(text)
    found = sum(len(f) for f in pieces if _fragment_found(f, mat))
    return found >= QUOTE_COVER * sum(len(f) for f in pieces)


def rubric_score(checks: dict[str, Any], ctx: dict[str, Any] | None = None,
                 verdict: dict[str, Any] | None = None) -> tuple[int, dict[str, float]] | None:
    """Opportunity score 0-100 + the points behind it; None if `kind` is missing or unknown (old-style verdict).
    `ctx` (set by enrich(), stored in the verdict): posts / sources of the lead, the vendor theme ("ban" /
    "resale") of a theme card, and whether paid_quote and stage_quote were found in what the judge read
    (False = not found; missing = not checked). `verdict`: its adjust / adjust_reason go on top (apply_adjust)."""
    ctx = ctx or {}
    kind = _pick(checks.get("kind"), RUBRIC_BASE)
    if kind is None:
        return None
    theme_kind = ctx.get("theme") == "ban" and kind in BAN_THEME_NOT
    if theme_kind:
        kind = "需求吐槽"  # a ban wave with some 代充 ads in it is still a ban wave (BAN_THEME_HINT)
    paid = _pick(checks.get("paid"), ("已核实", "自述"))
    resale = kind == "代充卖号"
    unproven = kind in ("独立产品赚钱", "代充卖号") and paid and ctx.get("paid_quote_ok") is False
    if kind == "独立产品赚钱" and (not paid or unproven):
        kind = "新工具无收入"  # "makes money" without a paid word in the material, or with one that is not in it
    earning = kind == "独立产品赚钱" or (resale and paid and not unproven)  # a 代充 shop with sales in the material
    parts: dict[str, float] = {"base": RUBRIC_BASE["独立产品赚钱" if earning else kind]}
    if theme_kind:
        parts["theme_kind"] = 0
    if unproven:
        parts["paid_quote_missing"] = 0
    product = kind in ("独立产品赚钱", "新工具无收入", "代充卖号")
    if earning:
        parts["paid"] = RUBRIC_PAID[paid]
        st = _pick(checks.get("stage"), RUBRIC_STAGE)
        if st == "刚起步" and ctx.get("stage_quote_ok") is not True and "stage_quote_ok" in ctx:
            parts["stage_unproven"] = 0  # 「刚起步」 needs a launch date or a first sale written in the material
        elif st:
            parts["stage"] = RUBRIC_STAGE[st]
        # the provider's numbers know about growth; the judge only sees one post and mostly says 不知道
        tr = "起量快" if ctx.get("fast") else _pick(checks.get("traction"), RUBRIC_TRACTION)
        if tr:
            parts["traction"] = RUBRIC_TRACTION[tr]
        if (usd := ctx.get("usd_30d")) is not None:
            low = next((pts for below, pts in RUBRIC_VERIFIED_USD if usd < below), None)
            if low is not None:
                parts["small_revenue"] = low
    if product and (c := _pick(checks.get("copyable"), RUBRIC_COPY)):
        parts["copyable"] = RUBRIC_COPY[c]
    if product and (nv := _pick(checks.get("novelty"), RUBRIC_NOVELTY)):
        parts["novelty"] = RUBRIC_NOVELTY[nv]
    heat_table = RUBRIC_HEAT_PRODUCT if product else RUBRIC_HEAT if kind in ("大厂发布", "需求吐槽") else {}
    if (h := _pick(checks.get("heat"), heat_table)):
        parts["heat"] = heat_table[h]
    if kind in ("大厂发布", "需求吐槽", "代充卖号") and (d := _pick(checks.get("cn_demand"), RUBRIC_CN_DEMAND)):
        parts["cn_demand"] = RUBRIC_CN_DEMAND[d]
    posts, sources = int(ctx.get("posts") or 0), int(ctx.get("sources") or 0)
    if kind == "需求吐槽" and posts >= SCALE_MIN_POSTS and parts.get("heat", 0) >= 0:
        parts["scale"] = min(SCALE_POSTS_MAX, round(3.5 * math.log2(posts / 5))) + min(SCALE_SOURCES_MAX, 2 * max(0, sources - 2))
    gap = str(checks.get("gap") or "").strip()
    if not gap or gap.startswith("无") or not (gap[:1] in "AB" or "用不上" in gap or "没人做" in gap):
        parts["gap"] = RUBRIC_GAP_NONE
    supply_table = RUBRIC_SUPPLY_VENDOR if kind in ("大厂发布", "需求吐槽") else RUBRIC_SUPPLY
    if (sup := _pick(checks.get("cn_supply"), supply_table)):
        parts["cn_supply"] = supply_table[sup]
    # checks.red_line is a tag on the card (and holds back how-to briefs), not points
    try:
        parts["strength"] = max(0, min(9, int(float(checks.get("strength")))))
    except (TypeError, ValueError):
        parts["strength"] = 4
    apply_adjust(parts, kind, verdict)
    # weak leads (news, crowded markets) run below zero; 1 + strength keeps them apart instead of piling them at 0
    return int(max(1 + parts["strength"], min(100, sum(parts.values())))), parts


# ───────────── the judge's own plus or minus, on top of the table ─────────────
# The rubric is a lookup table: a good lead outside its 7 kinds, or a fact it has no row for, gets nothing for it.
# The judge may add or take off up to ADJUST_MAX points, with one sentence why (shown on the card). No reason → 0.
# It cannot lift plain news (新闻其他: no offering, nothing to act on). Since v10 代充 / red-line leads can.
ADJUST_MAX = 10
ADJUST_NO_PLUS = ("新闻其他",)
RED_LINE_TAG = "标签：涉及灰色做法（研判判定，不影响分数）"
# a minus whose reason is the topic, not a fact the table missed (compute.cheap: 「主打无审查，国内合规上不能照做」 -3)
TOPIC_MINUS = re.compile(r"合规|违规|违法|敏感|灰色|灰产|红线|成人|色情|审查|风控|代充|卖号|洗钱|跑分|政策风险|监管")
BAN_THEME_NOT = ("代充卖号", "新闻其他")  # kinds a ban theme card is not (ctx theme "ban" → 需求吐槽)


def parse_adjust(value: Any, reason: Any) -> tuple[int, str]:
    """The judge's adjust as an int in ±ADJUST_MAX (0 if it is not a number) and its reason ('' if none given)."""
    try:
        n = int(round(float(str(value).strip().lstrip("+"))))
    except (TypeError, ValueError):
        n = 0
    r = str(reason or "").strip()
    if r in ("无", "不适用", "none", "None", "N/A", "-", "—"):
        r = ""
    return max(-ADJUST_MAX, min(ADJUST_MAX, n)), r[:120]


def apply_adjust(parts: dict[str, float], kind: str, verdict: dict[str, Any] | None) -> None:
    """Put the accepted part of the judge's adjust into `parts` (in place): parts["adjust"] when it counts,
    parts["adjust_rejected"] = 0 when the judge gave one that does not (no reason, or a plus for a kind in
    ADJUST_NO_PLUS)."""
    if not verdict:
        return
    n, reason = parse_adjust(verdict.get("adjust"), verdict.get("adjust_reason"))
    if n == 0:
        return
    if not reason or (n > 0 and kind in ADJUST_NO_PLUS) or (n < 0 and TOPIC_MINUS.search(reason)):
        parts["adjust_rejected"] = 0
        return
    parts["adjust"] = n


def adjust_note(verdict: dict[str, Any] | None) -> str | None:
    """「研判加分 +6：……」 for the card, when the verdict's adjust counted."""
    n = ((verdict or {}).get("score_parts") or {}).get("adjust")
    if not n:
        return None
    return f"研判{'加' if n > 0 else '减'}分 {int(n):+d}：{(verdict or {}).get('adjust_reason') or ''}"


def rule_nudge(rule: float) -> float:
    """What the rule score adds to a verdict: ±RULE_NUDGE_MAX at most, 0 at a rule score of 50."""
    return round(max(-RULE_NUDGE_MAX, min(RULE_NUDGE_MAX, RULE_NUDGE_SLOPE * (rule - 50))), 1)


def revenue_note(verdict: dict[str, Any]) -> str:
    """The card's line about points that came from provider-verified numbers ('' when none did). Starts with
    「LLM 研判」 so a rescore takes it off together with the verdict line."""
    parts, ctx = verdict.get("score_parts") or {}, verdict.get("ctx") or {}
    usd = ctx.get("usd_30d")
    if usd is None:
        return ""
    if parts.get("small_revenue"):
        return f"LLM 研判依据：已核实的近 30 天收入只有 ${usd:,.0f}（{parts['small_revenue']:+.0f}）"
    if ctx.get("fast") and parts.get("traction", 0) > 0:
        return f"LLM 研判依据：已核实的近 30 天收入 ${usd:,.0f}，刚上线或翻倍增长，起量快（{parts['traction']:+.0f}）"
    return ""


def blend(breakdown: ScoreBreakdown, extra: dict[str, Any] | None) -> ScoreBreakdown:
    """Put the verdict on the lead (in place): total = verdict + a small nudge from the rule score.
    `breakdown.total` must be the rule score when called; it stays in components["rule"]. No verdict → rules alone.

    Until 2026-12-20 this was 0.4 × rule + 0.6 × verdict. The rule score grows with the number of posts
    (keyword hits are summed over all of them; a 100-post topic hits every group and lands at ~95), so 40% of it
    let topics the judge rated 12 sit in the feed's top 40 and vendor topic cards hold the top 8."""
    if not extra or extra.get("opportunity_score") is None:
        return breakdown
    rule, llm_s = breakdown.total, extra["opportunity_score"]
    nudge = rule_nudge(rule)
    breakdown.total = round(max(0.0, min(100.0, llm_s + nudge)), 1)
    breakdown.components["llm"] = float(llm_s)
    breakdown.components["rule"] = round(float(rule), 1)
    breakdown.reasons.insert(0, f"LLM 研判：{llm_s} 分，规则分 {rule:.0f} 微调 {nudge:+.1f}"
                                f" — {extra.get('one_liner_zh', '')}")
    if (note := adjust_note(extra)):
        breakdown.reasons.insert(1, note)
    if (note := revenue_note(extra)):
        breakdown.reasons.insert(1, note)
    if _pick((extra.get("checks") or {}).get("red_line"), ("是",)):
        breakdown.reasons.append(RED_LINE_TAG)
    bt = extra.get("barrier_type")
    if bt == "无":
        bt = infer_barrier(extra.get("barrier_desc_zh") or "") or "无"  # desc names a barrier → don't say 无
    if bt in ("访问门槛", "支付门槛", "操作门槛", "政策变化", "复刻差", "无"):
        breakdown.barrier_type = bt
    return breakdown


TITLE_SYSTEM = (
    "你是科技与财经资讯编辑。把每条英文标题改写成中文，给普通中国读者一眼看懂这是什么。用大白话，不用行话和缩写，"
    "陌生的英文产品名要带上它是什么（如「开源绘图工具 ComfyUI」）。"
    "股票公告写成「公司名（代码）：事件」，如 8-K 的 Item 2.02 是财报、5.02 是高管变动、1.01 是重大合同；"
    "币种保留英文代码。"
    "title_zh：不超过 28 字；GitHub 仓库/产品要写出「名字：做什么用的」，专有名词（产品名、模型名、公司名）保留英文原文；"
    "推文/帖子提炼核心意思，不要逐字翻译，收入金额保留原币种。"
    "gist_zh：不超过 40 字，补充一句关键信息（面向谁、亮点或数字），没有可补充的就写空字符串。"
    "只输出一个 JSON 对象：{\"编号\": [\"title_zh\", \"gist_zh\"], ...}，编号与输入一致，不要任何其它文字。"
)


def translate_titles(rows: list[tuple[str, str, str]], client: httpx.Client | None = None,
                     batch: int = 40) -> dict[str, tuple[str, str, str]]:
    """rows: (event_id, title, context) → {event_id: (title, title_zh, gist_zh)}. Failed batches are skipped."""
    if not configured() or not rows:
        return {}
    model = os.environ.get("FS_LLM_TITLE_MODEL") or None

    def one(chunk: list[tuple[str, str, str]]) -> dict[str, tuple[str, str, str]]:
        user = "\n".join(f"{n}. {t}" + (f"  〔相关：{c}〕" if c else "") for n, (_, t, c) in enumerate(chunk, 1))
        try:
            raw = _call(user, client, system=TITLE_SYSTEM, max_tokens=150 * len(chunk), model=model)
            m = re.search(r"\{.*\}", raw, re.S)
            data = json.loads(m.group(0)) if m else {}
        except Exception as e:
            log.warning("title batch failed: %s: %s", type(e).__name__, str(e)[:160])
            return {}
        got: dict[str, tuple[str, str, str]] = {}
        for n, (eid, title, _) in enumerate(chunk, 1):
            v = data.get(str(n))
            if isinstance(v, str):
                v = [v, ""]
            if isinstance(v, list) and v and str(v[0]).strip():
                got[eid] = (title, str(v[0]).strip()[:80], str(v[1]).strip()[:80] if len(v) > 1 else "")
        return got

    out: dict[str, tuple[str, str, str]] = {}
    for got in pmap(one, [rows[i:i + batch] for i in range(0, len(rows), batch)]):
        out.update(got)
    return out
