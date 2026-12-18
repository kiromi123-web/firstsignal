"""Chinese-diffusion check: has this thing already shown up in the Chinese internet?

Two backends, two numbers kept apart:
  · sov2ex.com (V2EX full-text, no key): post count, earliest / latest post. The comparable baseline
    for look-backs, and the existing saturation rule (≥20 posts).
  · 博查 Bocha web search (BOCHA_API_KEY, ¥0.036 per call): the Chinese web beyond one forum — news
    portals, 掘金, 人人都是产品经理, IT之家… Its "total matches" is a fuzzy engine estimate (1.16M for
    "GPT-6.3 Astra 中转"), so the number we keep is how many of the top ~50 results from the last 30 days
    really name the term (every word present in title or snippet). One call per lead, capped per day.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .sources._http import make_client, parse_iso

SOV2EX = "https://www.sov2ex.com/api/search"
BOCHA = "https://api.bochaai.com/v1/web-search"
BOCHA_DAILY = 100      # calls per UTC day (≈ ¥3.6/day, ≈ ¥108/month); FS_BOCHA_DAILY overrides
WEB_DAYS = 30


def _norm(s: str) -> str:
    return re.sub(r"[\s\-_·•.,，。:：|]+", " ", (s or "").lower()).strip()


def _names(term: str, text: str) -> bool:
    """Every word of the term appears in the text ("GPT-6.3 Astra 中转" → gpt 6 3 astra 中转)."""
    t = _norm(text)
    return all(w in t for w in _norm(term).split())


def web_used(store, now: datetime) -> int:
    if store is None:
        return 0
    row = store.conn.execute("SELECT SUM(value) FROM metric_snapshots WHERE key=? AND metric='calls'",
                             (f"bocha:{now:%Y-%m-%d}",)).fetchone()
    return int(row[0] or 0) if row else 0


def web_check(term: str, client: httpx.Client, key: str, now: datetime | None = None,
              days: int = WEB_DAYS) -> dict[str, Any] | None:
    """博查: of the top ~50 Chinese web results from the last `days`, how many really name `term`."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    resp = client.post(BOCHA, headers={"Authorization": f"Bearer {key}"},
                       json={"query": term, "freshness": f"{since:%Y-%m-%d}..{now:%Y-%m-%d}", "count": 50, "summary": False})
    resp.raise_for_status()
    d = resp.json()
    if d.get("code") not in (200, None):
        raise httpx.HTTPError(f"bocha code {d.get('code')}: {d.get('msg')}")
    vals = ((d.get("data") or {}).get("webPages") or {}).get("value") or []
    hits = []
    for v in vals:
        if not _names(term, f"{v.get('name', '')} {v.get('snippet', '')}"):
            continue
        try:
            dt = parse_iso(v.get("datePublished") or "")
            dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            dt = None
        hits.append((dt, v))
    week = now - timedelta(days=7)
    dated = sorted(dt for dt, _ in hits if dt)
    return {
        "backend": "博查(全网中文)", "term": term, "days": days, "results": len(vals), "hits": len(hits),
        "hits_7d": sum(1 for dt, _ in hits if dt and dt >= week),
        "first_seen": dated[0].isoformat() if dated else None,
        "sites": [s for s, _ in Counter(v.get("siteName") or "" for _, v in hits).most_common(5) if s],
        "examples": [{"title": (v.get("name") or "")[:80], "url": v.get("url"), "site": v.get("siteName"),
                      "created": dt.isoformat() if dt else None}
                     for dt, v in sorted(hits, key=lambda h: h[0] or now, reverse=True)[:3]],
        "checked_at": now.isoformat(),
    }


def _web(terms: list[str], c: httpx.Client, store, now: datetime, web_term: str | None) -> dict[str, Any] | None:
    """One 博查 call for the lead (its first, most specific search term) when a key and budget remain."""
    key = os.environ.get("BOCHA_API_KEY", "")
    term = web_term or next((t.strip() for t in terms if t and t.strip()), "")
    if not key or not term or web_used(store, now) >= int(os.environ.get("FS_BOCHA_DAILY", BOCHA_DAILY)):
        return None
    try:
        res = web_check(term, c, key, now)
    except (httpx.HTTPError, ValueError):
        res = None
    if store is not None:
        store.add_snapshot(f"bocha:{now:%Y-%m-%d}", "calls", 1.0, now)
    return res


def _query(client: httpx.Client, q: str, order: int, size: int = 3) -> dict[str, Any]:
    # order=0 → newest first, order=1 → oldest first
    # sov2ex rejects quoted phrases (ES error); operator=and requires every word to match
    resp = client.get(SOV2EX, params={"q": q, "size": size, "sort": "created", "order": order, "operator": "and"})
    resp.raise_for_status()
    return resp.json()


def _dt(src: dict) -> datetime | None:
    try:
        dt = parse_iso(src["created"])
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None


def check(terms: list[str], client: httpx.Client | None = None, store=None, web_term: str | None = None,
          now: datetime | None = None) -> dict[str, Any] | None:
    """Search each term on V2EX; return the strongest result, or None if every query failed.
    With BOCHA_API_KEY (and `store` for the daily budget) the result also carries `web`: 博查 for the
    first term, or `web_term` (a look-back repeats the term the first check used)."""
    c = make_client(client)
    now = now or datetime.now(timezone.utc)
    best: dict[str, Any] | None = None
    for term in [t.strip() for t in terms if t and t.strip()][:4]:
        try:
            newest = _query(c, term, order=0)
            total = int(newest.get("total") or 0)
            oldest = _query(c, term, order=1, size=1) if total else {"hits": []}
        except (httpx.HTTPError, ValueError):
            continue
        hits_new = [h.get("_source", {}) for h in newest.get("hits", [])]
        hits_old = [h.get("_source", {}) for h in oldest.get("hits", [])]
        res = {
            "backend": "sov2ex(V2EX)",
            "term": term,
            "total": total,
            "first_seen": (_dt(hits_old[0]).isoformat() if hits_old and _dt(hits_old[0]) else None),
            "last_seen": (_dt(hits_new[0]).isoformat() if hits_new and _dt(hits_new[0]) else None),
            "examples": [
                {"title": s.get("title", "")[:80], "url": f"https://www.v2ex.com/t/{s.get('id')}",
                 "created": s.get("created")}
                for s in hits_new[:2] if s.get("id")
            ],
        }
        if best is None or res["total"] > best["total"]:
            best = res
    if best is not None:
        best["checked_at"] = now.isoformat()
        web = _web(terms, c, store, now, web_term)
        if web is not None:
            best["web"] = web
    return best


def describe(res: dict[str, Any] | None, first_seen: datetime) -> str:
    """One-line Chinese summary for cards."""
    if res is None:
        return "中文扩散：检测失败（V2EX 搜索不可用）"
    if res["total"] == 0:
        return f"中文扩散：V2EX 全站搜「{res['term']}」0 条 → 中文圈尚未出现"
    lead = ""
    if res.get("first_seen"):
        zh_first = datetime.fromisoformat(res["first_seen"])
        days = (zh_first - first_seen).total_seconds() / 86400
        lead = f"，中文圈首帖 {zh_first:%Y-%m-%d}（{'晚于' if days >= 0 else '早于'}海外首发 {abs(days):.0f} 天）"
    return f"中文扩散：V2EX 全站「{res['term']}」{res['total']} 条{lead}" + web_text(res.get("web"))


def web_text(web: dict[str, Any] | None) -> str:
    if not web:
        return ""
    sites = "、".join(web.get("sites") or [])
    return (f"；全网中文（博查）近 {web.get('days', WEB_DAYS)} 天前 {web.get('results')} 条结果里 {web.get('hits')} 条提到「{web.get('term')}」"
            + (f"（近 7 天 {web.get('hits_7d')} 条，{sites}）" if web.get("hits") else ""))
