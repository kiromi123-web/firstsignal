"""Paid look-ups for tech leads: price / competitor search for briefs, and overseas search interest.

  · Serper (Google web results, ~$1 per 1000): before a brief is written, one Chinese query
    ("<闲鱼关键词> 价格") and one English query ("<product> pricing"). The snippets go into the brief's
    material, so the price can be quoted from a real page instead of 「材料里没有价格数据」 (62 of the first
    66 briefs said that).
  · Tavily (page text, $8 per 1000; 1000 free a month): only when no Serper snippet has a price in it —
    the price is usually in the page body, not the snippet. Only the sentences with a price are kept.
  · SerpApi Google Trends (250 free a month): 90 days of worldwide search interest for the product name.
    Overseas side only — Google is blocked in mainland China, so its China numbers mean nothing; the
    domestic side is the 博查 count in zh_check.

Each service has a daily cap (FS_SERPER_DAILY / FS_TAVILY_DAILY / FS_SERPAPI_DAILY), counted in
metric_snapshots. HTTP calls may run in worker threads; budget reads and writes stay on the caller's thread.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .sources._http import make_client

log = logging.getLogger("firstsignal.lookup")

SERPER = "https://google.serper.dev/search"
TAVILY = "https://api.tavily.com/search"
SERPAPI = "https://serpapi.com/search.json"
KEYS = {"serper": "SERPER_API_KEY", "tavily": "TAVILY_API_KEY", "serpapi": "SERPAPI_API_KEY"}
DAILY = {"serper": 80, "tavily": 30, "serpapi": 8}   # ≈ 2400 / 900 / 240 a month
TREND_EVERY_DAYS = 7

PRICE = re.compile(r"(?:[¥￥$€£]\s?\d)|(?:\d[\d,.]*\s?(?:元|块|美元|美金|刀|usd|/\s?月|/\s?mo|per month|a month|/\s?年|/\s?yr|per year))", re.I)
_CJK = re.compile(r"[一-鿿]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_trends (
    event_id TEXT PRIMARY KEY, term TEXT NOT NULL, data TEXT NOT NULL, ts TEXT NOT NULL
);
"""


# ───────────── budget ─────────────

def key(name: str) -> str:
    return os.environ.get(KEYS[name], "")


def budget_left(store, name: str, now: datetime | None = None) -> int:
    if not key(name) or store is None:
        return 0
    now = now or datetime.now(timezone.utc)
    cap = int(os.environ.get(f"FS_{name.upper()}_DAILY", DAILY[name]))
    row = store.conn.execute("SELECT SUM(value) FROM metric_snapshots WHERE key=? AND metric='calls'",
                             (f"{name}:{now:%Y-%m-%d}",)).fetchone()
    return max(0, cap - int((row[0] if row else 0) or 0))


def record(store, name: str, n: int, now: datetime | None = None) -> None:
    if n and store is not None:
        now = now or datetime.now(timezone.utc)
        store.add_snapshot(f"{name}:{now:%Y-%m-%d}", "calls", float(n), now)


# ───────────── terms ─────────────

def en_term(verdict: dict[str, Any]) -> str | None:
    """The product's own (Latin-script) name: the judge's first search term is usually it ("Soundboost")."""
    for t in verdict.get("zh_search_terms") or []:
        t = str(t).strip()
        if t and not _CJK.search(t) and len(t) <= 40:
            return t
    return None


def name_like(term: str | None) -> bool:
    """Trends only means something for a name ("Soundboost", "Skydive ChatGPT"); a generic phrase like
    "brand protection agency" measures the whole category (it read "56× rising" in the trial)."""
    return bool(term) and any(ch.isupper() for ch in term) and len(term.split()) <= 3


def zh_term(verdict: dict[str, Any]) -> str | None:
    for t in (verdict.get("xianyu_keywords_zh") or []) + (verdict.get("zh_search_terms") or []):
        t = str(t).strip()
        if t and _CJK.search(t):
            return t[:30]
    return None


# ───────────── searches (no DB access: safe in worker threads) ─────────────

# Briefs run ~30 at once; Serper answered 429 to 8 of the first 50 parallel queries in production.
_GATE = threading.BoundedSemaphore(3)


def _send(fn, *args, **kw) -> httpx.Response:
    """At most 3 look-up requests in flight; a 429 is retried twice after 2 s / 4 s."""
    for attempt in range(3):
        with _GATE:
            r = fn(*args, **kw)
        if r.status_code != 429 or attempt == 2:
            return r
        time.sleep(2 * (attempt + 1))
    return r

def _site(url: str) -> str:
    return (url.split("/")[2] if "//" in url else "").removeprefix("www.")


def _title_site(title: str) -> str:
    """「xx 收费标准 - 知乎」 → 知乎: the site name Google puts at the end of a title, when it is short."""
    m = re.search(r"(?:\s(?:-|\||–|—)\s*|\s?_)([^-|_–—]{2,20})$", title or "")
    return m.group(1).strip() if m else ""


def _serper_row(o: dict[str, Any]) -> dict[str, Any]:
    url, title = o.get("link") or "", (o.get("title") or "")[:120]
    site = _site(url)
    # Results Google wraps in a /goto?url=… redirect (most of them for gl=cn/sg/hk) hide the real address and the
    # redirect does not resolve for us; the site is then whatever the title names, or unknown — never "google.com".
    if site == "google.com" and "/goto" in url:
        site = _title_site(title) or "网站不明"
        via = "Google 摘要（原链接被 Google 包装）"
    else:
        via = "Google"
    return {"title": title, "snippet": (o.get("snippet") or "")[:400], "url": url, "site": site,
            "date": o.get("date"), "via": via}


def serper(client: httpx.Client, q: str, lang: str, api_key: str | None = None) -> list[dict[str, Any]]:
    zh = lang == "zh"
    r = _send(client.post, SERPER, headers={"X-API-KEY": api_key or key("serper")},
                    json={"q": q, "gl": "cn" if zh else "us", "hl": "zh-cn" if zh else "en", "num": 8, "tbs": "qdr:y"})
    r.raise_for_status()
    return [_serper_row(o) for o in (r.json().get("organic") or []) if o.get("link")]


def _price_sentences(text: str, limit: int = 3) -> str:
    parts = re.split(r"(?<=[。！？.!?\n])\s*", text or "")
    hits = [p.strip()[:300] for p in parts if PRICE.search(p) and len(p.strip()) >= 8]
    return " … ".join(dict.fromkeys(hits[:limit]))


def tavily(client: httpx.Client, q: str, api_key: str | None = None) -> list[dict[str, Any]]:
    r = _send(client.post, TAVILY, headers={"Authorization": f"Bearer {api_key or key('tavily')}"},
                    json={"query": q, "max_results": 3, "search_depth": "basic", "include_raw_content": True})
    r.raise_for_status()
    out = []
    for x in r.json().get("results") or []:
        body = _price_sentences(x.get("raw_content") or x.get("content") or "")
        if body:
            out.append({"title": (x.get("title") or "")[:120], "snippet": body[:600], "url": x.get("url") or "",
                        "site": _site(x.get("url") or ""), "date": x.get("published_date"), "via": "Tavily 正文"})
    return out


def search_for_brief(verdict: dict[str, Any], allow: dict[str, int], client: httpx.Client | None = None) -> dict[str, Any] | None:
    """Price / competitor look-up for one lead within `allow` calls per service. Returns what was searched and found."""
    c = client or make_client(None, timeout=30.0)
    zh, en = zh_term(verdict), en_term(verdict)
    plan = ([(f"{zh} 价格", "zh")] if zh else []) + ([(f"{en} pricing", "en")] if en else [])
    plan = plan[:allow.get("serper", 0)]
    calls = {"serper": 0, "tavily": 0}
    results: list[dict[str, Any]] = []
    for q, lang in plan:
        calls["serper"] += 1
        try:
            results += serper(c, q, lang)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("serper %r failed: %s", q, e)
    tq = f"{en} price" if en else (f"{zh} 价格 多少钱" if zh else None)
    if tq and allow.get("tavily", 0) > 0 and not any(PRICE.search(r["snippet"]) for r in results):
        calls["tavily"] += 1
        try:
            results += tavily(c, tq)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("tavily %r failed: %s", tq, e)
    if not calls["serper"] and not calls["tavily"]:
        return None
    seen, uniq = set(), []
    for r in results:
        if r["url"] not in seen:
            seen.add(r["url"])
            uniq.append(r)
    return {"queries": [q for q, _ in plan] + ([tq] if calls["tavily"] else []), "results": uniq[:14], "calls": calls}


# ───────────── Google Trends (overseas interest) ─────────────

NO_DATA = "hasn't returned any results"


def trend(client: httpx.Client, term: str, api_key: str | None = None) -> dict[str, Any]:
    r = client.get(SERPAPI, params={"engine": "google_trends", "q": term, "date": "today 3-m", "data_type": "TIMESERIES",
                                    "api_key": api_key or key("serpapi")})
    r.raise_for_status()
    d = r.json()
    if d.get("error"):
        if NO_DATA in str(d["error"]):   # too few searches: a real answer ("none"), not a failure
            return summarize_trend(term, [])
        raise httpx.HTTPError(str(d["error"])[:200])
    tl = (d.get("interest_over_time") or {}).get("timeline_data") or []
    pts = []
    for x in tl:
        try:
            v = (x.get("values") or [{}])[0].get("extracted_value")
            pts.append((datetime.fromtimestamp(int(x["timestamp"]), timezone.utc), float(v or 0)))
        except (KeyError, TypeError, ValueError):
            continue
    return summarize_trend(term, pts)


def summarize_trend(term: str, pts: list[tuple[datetime, float]]) -> dict[str, Any]:
    """Recent two weeks vs the 10 weeks before, peak, and a one-word reading. Values are Google's 0–100 index."""
    if not pts or max(v for _, v in pts) == 0:
        return {"term": term, "state": "none", "label": "搜索量太小，Google Trends 没有数据"}
    end = pts[-1][0]
    recent = [v for t, v in pts if t > end - timedelta(days=14)]
    before = [v for t, v in pts if t <= end - timedelta(days=14)]
    avg = lambda xs: sum(xs) / len(xs) if xs else 0.0  # noqa: E731
    r_avg, b_avg = avg(recent), avg(before)
    peak_t, peak_v = max(pts, key=lambda p: p[1])
    last = pts[-1][1]
    ratio = round(r_avg / b_avg, 1) if b_avg > 0 else None
    days_since_peak = (end - peak_t).days
    if b_avg == 0 and r_avg > 0:
        state, label = "new", f"近两周才开始有人搜（峰值在 {peak_t:%m-%d}）"
    elif days_since_peak <= 7 and last >= 0.5 * peak_v:
        state, label = "rising", f"正在升温：峰值就在 {peak_t:%m-%d}" + (f"，近两周是之前的 {ratio} 倍" if ratio else "")
    elif last < 0.5 * peak_v:
        state, label = "cooling", f"在回落：{peak_t:%m-%d} 到顶后现在只有峰值的 {round(100 * last / peak_v)}%"
    elif ratio and ratio >= 1.5:
        state, label = "rising", f"在涨：近两周是之前的 {ratio} 倍"
    else:
        state, label = "flat", "平稳" + (f"（近两周是之前的 {ratio} 倍）" if ratio else "")
    weekly = [round(avg([v for t, v in pts if end - timedelta(days=7 * (i + 1)) < t <= end - timedelta(days=7 * i)]))
              for i in range(12, -1, -1)]
    return {"term": term, "state": state, "label": label, "ratio": ratio, "recent_avg": round(r_avg, 1),
            "before_avg": round(b_avg, 1), "peak": f"{peak_t:%Y-%m-%d}", "last": last, "weekly": weekly}


def get_trend(store, event_id: str) -> dict[str, Any] | None:
    store.conn.executescript(SCHEMA)
    row = store.conn.execute("SELECT term, data, ts FROM lead_trends WHERE event_id=?", (event_id,)).fetchone()
    return json.loads(row[1]) | {"ts": row[2]} if row else None


def run_due_trends(store, es, min_score: float, now: datetime | None = None, limit: int | None = None,
                   client: httpx.Client | None = None) -> int:
    """Top tech leads with a product name, not looked up in the last week: one Trends call each (daily cap)."""
    now = now or datetime.now(timezone.utc)
    left = budget_left(store, "serpapi", now) if limit is None else min(limit, budget_left(store, "serpapi", now))
    if left <= 0:
        return 0
    store.conn.executescript(SCHEMA)
    recent = {r[0] for r in store.conn.execute("SELECT event_id FROM lead_trends WHERE ts >= ?",
                                               ((now - timedelta(days=TREND_EVERY_DAYS)).isoformat(),))}
    c = client or make_client(None, timeout=60.0)
    done = 0
    for ev in es.list_events(min_score=min_score, board="tech", limit=200):
        if done >= left:
            break
        term = en_term(ev.get("llm") or {})
        if ev["id"] in recent or not name_like(term):
            continue
        done += 1
        try:
            res = trend(c, term)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("trends %r failed: %s", term, e)
            continue
        with store.conn:
            store.conn.execute("INSERT OR REPLACE INTO lead_trends (event_id, term, data, ts) VALUES (?,?,?,?)",
                               (ev["id"], term, json.dumps(res, ensure_ascii=False), now.isoformat()))
    record(store, "serpapi", done, now)
    return done
