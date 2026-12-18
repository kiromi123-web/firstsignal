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

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

import httpx

from .models import Event, ScoreBreakdown

log = logging.getLogger("firstsignal.llm")

VERDICT_VERSION = 6  # bump when the prompt/fields change → cached verdicts get re-judged
FIELDS = ("one_liner_zh", "barrier_desc_zh", "bridge_ideas_zh", "risk_zh")
# Tuned for DeepSeek Flash against a stronger reference model (2026-12-18): fact checklist first, then a
# banded score table with worked examples. Kept as a text file so the evaluated wording ships byte-for-byte.
SYSTEM = (Path(__file__).parent / "prompts" / "barrier_gap.txt").read_text(encoding="utf-8").strip()
JUDGE_MAX_TOKENS = 1800

RETRY_WAIT = 1.5  # seconds, doubled per attempt (tests set it to 0)
_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}
_client: httpx.Client | None = None
_client_lock = threading.Lock()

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


def _prompt(event: Event, breakdown: ScoreBreakdown) -> str:
    lines = [f"标题：{event.title}", f"规则判定门槛类型：{breakdown.barrier_type}"]
    for it in event.items[:5]:
        lines.append(f"- [{it.source}/{it.layer}] {it.title} {it.url}\n  {(it.text or '')[:500]}")
    lines.append("规则评分理由：" + "；".join(breakdown.reasons))
    return "\n".join(lines)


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
    out["barrier_type"] = data.get("barrier_type")
    for k in ("headline_zh", "claim_status", "what_zh"):
        out[k] = data.get(k)
    for k in ("zh_search_terms", "xianyu_keywords_zh"):
        v = data.get(k) or []
        out[k] = [v] if isinstance(v, str) else [str(x) for x in v][:4]
    if isinstance(data.get("checks"), dict):  # the model's fact checklist (paid / heat / gap / cn_supply / red_line)
        out["checks"] = {str(k): str(v)[:200] for k, v in list(data["checks"].items())[:10]}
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


def enrich(event: Event, breakdown: ScoreBreakdown, client: httpx.Client | None = None) -> dict[str, Any] | None:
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


def blend(breakdown: ScoreBreakdown, extra: dict[str, Any] | None, weight: float = 0.6) -> ScoreBreakdown:
    """Mix the LLM opportunity score into the rule score (in place); rule score alone if LLM gave none."""
    if not extra or extra.get("opportunity_score") is None:
        return breakdown
    rule, llm_s = breakdown.total, extra["opportunity_score"]
    breakdown.total = round((1 - weight) * rule + weight * llm_s, 1)
    breakdown.components["llm"] = float(llm_s)
    breakdown.reasons.insert(0, f"LLM 研判：{llm_s} 分（规则 {rule:.0f} × {1 - weight:.1f} + LLM × {weight:.1f}）"
                                f" — {extra.get('one_liner_zh', '')}")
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
