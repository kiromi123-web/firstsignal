"""Story merge: events that retell one concrete story (same product / person, same number, same event).

Different people and sources retell the same story with nothing in common that topics.py or themes.py key
on: two YouTube Shorts about agentusecases.ai ("$1,800 last month") had titles "Does your business get
better with AI?" and "Better cash flowing asset: real estate or micro businesses?".

Two steps, precision first (a wrong merge hides a lead; a missed one only costs a duplicate card):
  1. candidates from a fingerprint, no model: shared specific site / repo / handle, near-identical text or
     title, or the same money amount together with a shared name or a matching Chinese headline. Vendor
     names never count (OpenAI's two launches are two stories).
  2. every candidate pair goes to the judge model with both events' material and a strict question; only
     "same": true with confidence >= CONFIRM_MIN links them. Every answer is cached (story_pairs), so a pair
     is asked once.
Confirmed links are kept per event key (story_links: member key → anchor key). The anchor is the event
with a verdict, the highest score, the most posts; members point to it with events.merged_into and their
posts are appended to it. Later tech runs union the linked groups in cluster() (see pipeline), so the card
keeps growing under the anchor's id and its verdict.

The market boards (cn 国内热点, stocks, crypto) use the same two steps with their own fingerprint
(market_fingerprint / market_candidates): hot-list titles are short and carry no site or handle, stock and
coin events carry a ticker. Their runs re-apply every link after saving (markets.run_boards), so a member
that a later run builds again is hidden again and its posts land on the anchor card.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

log = logging.getLogger("firstsignal.stories")

STORY_DAYS = 7
CONFIRM_MIN = 85
MAX_CALLS = int(os.environ.get("FS_STORY_CALLS", "120"))  # new pairs judged per run (the rest wait)
TEXT_SIM = 0.6  # body shingle Jaccard that makes a candidate on its own
TITLE_SIM = 0.6
HEAD_SIM = 0.35
STORY_MAX_ITEMS = 8  # bigger events are topics or old catch-alls: their material does not say which story they are
# The same author posting the same title again (a repost, a cross-post) is one story by construction; the
# judge still has to say same object + same event, but it often hedges on the shorter copy ("B is a
# truncated version", confidence 78), so such pairs need less confidence.
REPOST_MIN = 70
REPOST_TITLE_SIM = 0.6
REPOST_TEXT_SIM = 0.4  # the body too: one author's daily digest / Part 1 and Part 2 share a title, not a text
REPOST_HOURS = 96  # a weekly thread under the same title is a new thread, not a repost

SCHEMA = """
CREATE TABLE IF NOT EXISTS story_pairs (
    a TEXT NOT NULL, b TEXT NOT NULL, same INTEGER NOT NULL, confidence INTEGER, story TEXT, reason TEXT,
    signals TEXT, model TEXT, created_at TEXT NOT NULL, board TEXT NOT NULL DEFAULT 'tech', judged_same INTEGER,
    rule INTEGER, PRIMARY KEY (a, b, board)
);
CREATE TABLE IF NOT EXISTS story_links (
    member TEXT NOT NULL, anchor TEXT NOT NULL, created_at TEXT NOT NULL, board TEXT NOT NULL DEFAULT 'tech',
    PRIMARY KEY (member, board)
);
"""
# added later: which board a pair / link belongs to (rows from before are tech) and the judge's own yes/no
# before the confidence bar (NULL on rows from before)
MIGRATIONS = (("story_pairs", "board", "TEXT NOT NULL DEFAULT 'tech'"), ("story_pairs", "judged_same", "INTEGER"),
              ("story_links", "board", "TEXT NOT NULL DEFAULT 'tech'"),
              ("story_pairs", "rule", "INTEGER"))  # NEWS_RULE the pair was judged by (NULL: the strict prompt)

# News feeds (国内热点 and the keyword boards u:<id>): one hot topic is one card. Until 2026-12-22 cn was held to
# "the same single news item", so a hot search, the maker's answer to it and the 知乎 question about it were three
# cards, and the keyword boards were not merged at all. Raise NEWS_RULE after a change to NEWS_PROMPT: pairs an
# older rule called different are asked again and no longer keep groups apart.
NEWS_RULE = 1
NEWS_CONFIRM_MIN = 75
NEWS_MAX_ITEMS = 40  # a hot topic's card keeps taking in posts
NEWS_NAME_DF = 40  # a name in more cards than this (OpenAI) is not a topic
NEWS_NAME_HOURS = 72


def is_news(board: str) -> bool:
    return board == "cn" or board.startswith("u:")

# platforms and link hosts: a shared youtube.com says nothing about the story
_PLATFORMS = {
    "youtube.com", "youtu.be", "x.com", "twitter.com", "t.co", "reddit.com", "redd.it", "github.com", "github.io",
    "news.ycombinator.com", "ycombinator.com", "medium.com", "substack.com", "linkedin.com", "facebook.com",
    "instagram.com", "tiktok.com", "producthunt.com", "huggingface.co", "v2ex.com", "t.me", "telegram.org",
    "google.com", "apple.com", "apps.apple.com", "play.google.com", "bit.ly", "linktr.ee", "notion.so",
    "notion.site", "discord.gg", "discord.com", "openai.com", "anthropic.com", "claude.ai", "chatgpt.com",
    "gemini.google.com", "x.ai", "arxiv.org", "wikipedia.org", "bilibili.com", "zhihu.com", "weibo.com",
    "douyin.com", "toutiao.com", "baidu.com", "qq.com", "mp.weixin.qq.com", "juejin.cn", "sspai.com",
    "ithome.com", "huxiu.com", "36kr.com", "woshipm.com", "landian.news", "techmeme.com", "lobste.rs",
    "dev.to", "stripe.com", "gumroad.com", "lemonsqueezy.com", "vercel.app", "netlify.app", "itch.io",
    "mataroa.blog", "beehiiv.com", "kit.com", "convertkit.com", "patreon.com", "skool.com", "whop.com",
}
_DOMAIN = re.compile(r"(?<![\w.@-])((?:[a-z0-9][a-z0-9-]{0,40}\.)+(?:ai|com|io|app|dev|co|so|xyz|net|org|me|sh|gg|tv|"
                     r"cc|blog|site|tools|tech|studio|club|fm|to|ly|cn))(?![\w-])", re.I)
_REPO = re.compile(r"github\.com/([\w.-]+/[\w.-]+)", re.I)
_HANDLE = re.compile(r"(?<![\w.])@([A-Za-z0-9_]{3,20})")
_NAME = re.compile(r"\b([A-Z][a-z]{1,15}(?:\s+[A-Z][a-z]{1,15}){1,2})\b")  # "Alex Finn", "Drop Studio"
_CAMEL = re.compile(r"\b([A-Z][a-z]+[A-Z][A-Za-z]+|[a-z]+[A-Z][A-Za-z]+)\b")  # "PlugKit", "agentUseCases"
_CJK = re.compile(r"[\u4e00-\u9fff]")
_HANDLE_STOP = {"grok", "elonmusk", "openai", "anthropicai", "claudeai", "sama", "youtube", "github", "reddit"}

# money: "$1,800", "$45K", "45k MRR", "1800 美元", "4.5 万美元", "2 万元"
_USD = re.compile(r"(?:US)?\$\s?(\d[\d,]*(?:\.\d+)?)\s?(k|m|b|thousand|million|billion)?(?![a-z])"
                  r"|(?<![\d.])(\d[\d,]*(?:\.\d+)?)\s?(k|m)?\s?(?:usd|dollars|bucks|mrr|arr)(?![a-z])"
                  r"|(\d+(?:\.\d+)?)\s?(千|万|百万|亿)?\s?(?:美元|美金|刀(?![具片]))", re.I)
_CNY = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s?(千|万|百万|亿)?\s?(?:元|人民币|块钱)")
_SCALE = {"k": 1e3, "thousand": 1e3, "千": 1e3, "万": 1e4, "m": 1e6, "million": 1e6, "百万": 1e6, "亿": 1e8,
          "b": 1e9, "billion": 1e9}


def _num(v: str, mag: str | None) -> float | None:
    try:
        return float(v.replace(",", "")) * _SCALE.get((mag or "").lower(), 1)
    except ValueError:
        return None


def amounts(text: str) -> set[str]:
    """Money amounts as comparable tokens ("usd:1800", "cny:20000"). Below 300 they are mostly plan prices."""
    out = set()
    for m in _USD.finditer(text or ""):
        v = _num(m.group(1), m.group(2)) if m.group(1) else _num(m.group(3), m.group(4)) if m.group(3) else _num(m.group(5), m.group(6))
        if v and v >= 300:
            out.add(f"usd:{v:.0f}")
    for m in _CNY.finditer(text or ""):
        v = _num(m.group(1), m.group(2))
        if v and v >= 1000:
            out.add(f"cny:{v:.0f}")
    return out


def _vendor_words() -> set[str]:
    from .emergent import COMMON, VENDOR_ALIASES
    return {w.lower() for w in VENDOR_ALIASES} | COMMON


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s or "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _shingles(s: str, n: int = 5) -> set[str]:
    s = re.sub(r"https?://\S+|@\w+", " ", (s or "").lower())
    s = re.sub(r"[^\w\u4e00-\u9fff]+", " ", s).strip()
    return {s[i:i + n] for i in range(max(0, len(s) - n + 1))}


def _jac(a: set, b: set, at_least: float = 0.0) -> float:
    if not a or not b:
        return 0.0
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    if len(small) < at_least * len(big):  # Jaccard <= |small| / |big|
        return 0.0
    inter = len(small & big)
    return inter / (len(a) + len(b) - inter)


# Chinese headline words that say what kind of thing it is, not which one: two different 目录站 share them
_GENERIC_ZH = re.compile(r"自称|月入|年入|收入|美元|万|海外|国内|中文|独立开发者?|个人|用户|需要|仅限|上线|发布|做了|一个|产品|工具|"
                         r"AI|ai|智能体|代理|App|app|应用|网站|目录站|小工具|插件|模型|订阅|付费|外币卡|手机号|注册|付款")


@dataclass
class Fp:
    id: str
    key: str
    score: float
    n_items: int
    judged: bool
    first_seen: str
    title: str
    material: str  # what the judge reads
    brief: str = ""  # market boards: the material without the post list (see CONTAINED)
    ents: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)
    money: set[str] = field(default_factory=set)
    text: set[str] = field(default_factory=set)
    title_tokens: set[str] = field(default_factory=set)
    head: set[str] = field(default_factory=set)
    authors: set[str] = field(default_factory=set)
    at: datetime | None = None
    # market boards
    tickers: set[str] = field(default_factory=set)  # normalised ticker / coin / protocol names
    grams: set[str] = field(default_factory=set)  # title + Chinese headline: CJK bigrams and Latin words
    nums: set[str] = field(default_factory=set)  # specific numbers with their unit ("4.17亿", "25321辆", "42%")
    words: set[str] = field(default_factory=set)  # capitalised Latin names ("gala", "equiniti")
    usd: set[float] = field(default_factory=set)  # amounts in USD, compared with a 10% tolerance
    posts: frozenset = frozenset()  # (url, title, published_at) of every post


def body_key(text: str) -> str:
    return re.sub(r"\W+", "", (text or "").lower())[:200]


def boilerplate(rows: Iterable, texts: dict[str, str]) -> set[str]:
    """Bodies shared by 3+ events: a channel's or site's description under every video, not the story."""
    n: dict[str, int] = defaultdict(int)
    for r in rows:
        for k in {body_key(texts.get(i.get("url") or "", "")) for i in json.loads(r["items_json"])}:
            if len(k) >= 60:
                n[k] += 1
    return {k for k, c in n.items() if c >= 3}


def fingerprint(row: sqlite3.Row | dict, texts: dict[str, str], stop: set[str] | None = None,
                boiler: set[str] = frozenset()) -> Fp:
    """`row`: a stored event (id, canonical_key, title, score, items_json, llm_json, first_seen); `texts`: url → body."""
    from .normalize import title_tokens
    stop = stop if stop is not None else _vendor_words()
    items = json.loads(row["items_json"])
    llm = json.loads(row["llm_json"]) if row["llm_json"] else {}
    titles = [i.get("title") or "" for i in items]
    bodies = [t if body_key(t) not in boiler else "" for i in items for t in [texts.get(i.get("url") or "", "")]]
    zh = " ".join(str(llm.get(k) or "") for k in ("headline_zh", "what_zh", "one_liner_zh"))
    blob = "\n".join([row["title"], *titles, *(b[:1500] for b in bodies), zh])
    # only what the posts mention: the sites they were published on or link to (oschina, wsj, a blog) carry
    # many unrelated stories
    own = {re.sub(r"^www\.", "", (re.match(r"https?://([^/]+)", u or "") or [None, ""])[1].lower())
           for i in items for u in (i.get("url"), (i.get("metrics") or {}).get("linked_url"))}
    content = re.sub(r"https?://\S+", " ", blob)
    ents = set()
    for m in _DOMAIN.finditer(content):
        d = m.group(1).lower().removeprefix("www.")
        if d in own or d in _PLATFORMS or any(d.endswith("." + p) for p in _PLATFORMS) or d.split(".")[0] in stop:
            continue
        if re.search(r"(?:^|\.)(?:img|cdn|static|assets|i|pic)\d*\.", d):
            continue
        ents.add("d:" + d)
    ents |= {"r:" + r.lower() for r in _REPO.findall(blob)}
    authors = {(i.get("author") or "").lower().lstrip("@") for i in items} - {""}
    ents |= {"h:" + h.lower() for h in _HANDLE.findall(blob) if h.lower() not in _HANDLE_STOP | authors}
    names = {n.lower() for n in _NAME.findall(blob) if not all(w.lower() in stop for w in n.split())}
    names |= {n.lower() for n in _CAMEL.findall(blob) if n.lower() not in stop and len(n) >= 5}
    body = next((b for b in bodies if len(b) >= 120), max(bodies, key=len, default=""))  # the lead post's own text
    material = "\n".join([f"标题：{row['title']}"] + [f"- {t}" for t in dict.fromkeys(titles[:4]) if t != row["title"]]
                         + ([f"中文概要：{zh.strip()}"] if zh.strip() else []) + ([f"正文：{body[:700]}"] if body else []))
    return Fp(id=row["id"], key=row["canonical_key"], score=float(row["score"] or 0), n_items=len(items),
              judged=bool(llm.get("headline_zh")), first_seen=row["first_seen"], title=row["title"], material=material,
              ents=ents, names=names, money=amounts(blob), text=_shingles(body[:1500]) if len(body) >= 120 else set(),
              title_tokens=title_tokens(row["title"]) if not row["title"].startswith("@") else set(),
              head=_bigrams(_GENERIC_ZH.sub("", zh)), authors=authors - _BOT_AUTHORS,
              at=_parse(row["first_seen"]))


_BOT_AUTHORS = {"automoderator", "[deleted]", "deleted", "anonymous", "unknown", "admin"}


def _parse(ts: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _hours(a: Fp, b: Fp) -> float:
    return abs((a.at - b.at).total_seconds()) / 3600 if a.at and b.at else 0.0


def is_repost(a: Fp, b: Fp) -> bool:
    """Same author, (nearly) the same title and body, a few days apart at most."""
    return bool(a.authors & b.authors) and _hours(a, b) <= REPOST_HOURS and len(a.title_tokens) >= 3 \
        and _jac(a.title_tokens, b.title_tokens, REPOST_TITLE_SIM) >= REPOST_TITLE_SIM \
        and _jac(a.text, b.text, REPOST_TEXT_SIM) >= REPOST_TEXT_SIM


ENT_MAX_DF = 4  # an entity named by more events than this is a publisher, a platform or a meme, not a story


def signals(a: Fp, b: Fp, rare: Callable[[str], bool] = lambda e: True) -> list[str]:
    """Why two events might be one story (empty = not a candidate)."""
    out = []
    if ents := {e for e in a.ents & b.ents if rare(e)}:
        out.append("同一站点/仓库/账号 " + "、".join(sorted(ents)[:3]))
    if (t := _jac(a.text, b.text, TEXT_SIM)) >= TEXT_SIM:
        out.append(f"正文相似 {t:.2f}")
    if len(a.title_tokens) >= 4 and (t := _jac(a.title_tokens, b.title_tokens, TITLE_SIM)) >= TITLE_SIM:
        out.append(f"标题相似 {t:.2f}")
    if is_repost(a, b):
        out.append("同一作者重发 " + "、".join(sorted(a.authors & b.authors)[:1]))
    money = a.money & b.money
    if money:
        if {n for n in a.names & b.names if rare("n:" + n)}:
            out.append(f"同金额 {'、'.join(sorted(money)[:2])} + 同名 {'、'.join(sorted(a.names & b.names)[:2])}")
        elif (h := _jac(a.head, b.head)) >= HEAD_SIM:
            out.append(f"同金额 {'、'.join(sorted(money)[:2])} + 中文概要相似 {h:.2f}")
    return out


def candidates(fps: list[Fp]) -> list[tuple[Fp, Fp, list[str]]]:
    """Blocked pair search: only events sharing an entity, a name, an amount, a rare title word or a text
    shingle are compared."""
    df: dict[str, int] = defaultdict(int)
    for f in fps:
        for t in f.title_tokens:
            df[t] += 1
        for e in f.ents | {"n:" + n for n in f.names}:
            df[e] += 1
    rare = lambda e: df[e] <= ENT_MAX_DF
    blocks: dict[str, list[int]] = defaultdict(list)
    for i, f in enumerate(fps):
        keys = {*f.ents, *("n:" + n for n in f.names), *("m:" + m for m in f.money)}
        keys |= {"t:" + t for t in sorted(f.title_tokens, key=lambda t: df[t])[:3] if df[t] <= 30}
        keys |= {"s:" + s for s in sorted(f.text)[:: max(1, len(f.text) // 12)][:12]}  # sampled shingles
        keys |= {"a:" + a for a in f.authors}
        for k in keys:
            blocks[k].append(i)
    seen, out = set(), []
    for k, idx in blocks.items():
        if len(idx) > 60:  # a word everybody uses: not a block
            continue
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                i, j = idx[x], idx[y]
                if (i, j) in seen:
                    continue
                seen.add((i, j))
                a, b = fps[i], fps[j]
                if s := signals(a, b, rare):
                    out.append((a, b, s))
    return out


# ───────────── market boards: cn (国内热点), stocks, crypto ─────────────
# Hot-list titles are short and carry no site, handle or body; stock / coin events carry a ticker. A candidate
# needs, within MARKET_HOURS: the same ticker, or titles + Chinese headlines that share enough rare wording
# (idf-weighted bigram Jaccard), or a rare shared name with a matching amount. Two events about different
# tickers are never candidates. Old rolling-window duplicates (an mk: event whose posts all sit in another of
# the same ticker, from when the key was the window's first day) go to the judge too: the bigger one may
# hold another day's unrelated news.
MARKET_HOURS = 96
MK_SIM = 0.25  # idf-weighted Jaccard of title + headline wording that makes a candidate on its own
MK_SIM_LOW = 0.12  # ... with a shared specific number, two rare shared bigrams or a matching amount
MK_RARE_DF = 6
MK_WORD_DF = 8
MK_BLOCK = 80
_MK_NUM = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s?(%|亿|万|人|辆|家|名|倍|起|元|美元|个|只|股|[mkb](?![a-z]))?", re.I)
_MK_CODE = re.compile(r"[（(]\s*(\d{6}|\d{4,5}(?:\.HK)?|[A-Z][A-Z.]{1,5})\s*[)）]")
_MK_WORD = re.compile(r"(?<![A-Za-z])([A-Z][A-Za-z0-9]{2,})(?![A-Za-z])")
_MK_NOT_TICKER = {"ai", "etf", "sec", "ceo", "cfo", "hk", "us", "usd", "ipo", "gdp", "cpi", "ppi", "pmi", "fed", "nft",
                  "tvl", "dex", "cex", "eth", "otc", "a", "h", "st"}
_MK_SPLIT = re.compile(r"[^\w\u4e00-\u9fff]+")


def _ticker(name: str) -> str:
    name = name.strip().lower().removesuffix(".hk")
    return str(int(name)) if name.isdigit() else name


def _first_word(t: str) -> str:
    return t.split()[0] if " " in t else t


def _grams(s: str) -> set[str]:
    out = set()
    for seg in _MK_SPLIT.split(s or ""):
        out |= {"w:" + w for w in re.findall(r"[a-z][a-z0-9]+", seg.lower())}
        for part in re.split(r"[^\u4e00-\u9fff]+", seg):
            out |= {part[i:i + 2] for i in range(len(part) - 1)}
    return out


def _nums(s: str) -> set[str]:
    out = set()
    for m in _MK_NUM.finditer(s or ""):
        v, unit = m.group(1), (m.group(2) or "").lower()
        if v in {"2024", "2025", "2026", "2027", "2028", "24"}:
            continue
        if unit or "." in v or len(v) >= 3:
            out.add(v + unit)
    return out


def market_fingerprint(row: sqlite3.Row | dict) -> Fp:
    items = json.loads(row["items_json"])
    llm = json.loads(row["llm_json"]) if row["llm_json"] else {}
    head = str(llm.get("headline_zh") or "")
    titles = [str(i.get("title") or "") for i in items]
    tickers = {_ticker(str(e).split(":", 1)[-1]) for i in items for e in [(i.get("metrics") or {}).get("entity")] if e}
    tickers |= {_ticker(c) for t in [row["title"], *titles[:4]] for c in _MK_CODE.findall(t)}
    tickers = {t for t in tickers if t and t not in _MK_NOT_TICKER}
    usd = {float(a) for i in items for a in [(i.get("metrics") or {}).get("amount_usd")] if a}
    usd |= {float(m.split(":")[1]) for m in amounts(" ".join([row["title"], *titles[:4]])) if m.startswith("usd:")}
    # the card's own verdict says what it is about; its title is the most authoritative post's and can be
    # another day's news (a coin's trending card titled with its TVL jump)
    lines = [f"首次出现：{str(row['first_seen'])[:16].replace('T', ' ')} UTC"] + ([] if head else [f"标题：{row['title']}"])
    posts = [f"- [{str(i.get('published_at') or '')[5:16].replace('T', ' ')} {i.get('source') or ''}] {i.get('title') or ''}"
             for i in sorted(items, key=lambda i: str(i.get("published_at") or ""))[:6]]
    summary = [f"中文概要：{head}"] if head else []
    if what := str(llm.get("what_happened_zh") or llm.get("one_liner_zh") or ""):
        summary.append(f"经过：{what[:240]}")
    text = f"{row['title']} {head}"
    return Fp(id=row["id"], key=row["canonical_key"], score=float(row["score"] or 0), n_items=len(items),
              judged=bool(head), first_seen=row["first_seen"], title=row["title"],
              material="\n".join(lines + summary + ["包含的消息："] + posts), brief="\n".join(lines + summary),
              at=_parse(row["first_seen"]), tickers=tickers, grams=_grams(text), nums=_nums(text),
              names=news_names(text), words={w.lower() for w in _MK_WORD.findall(" ".join([row["title"], *titles[:4]]))} - _MK_NOT_TICKER,
              usd=usd, posts=frozenset(map(_post, items)))


_NEWS_NAME = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*(?![A-Za-z0-9])")
_NEWS_BOOK = re.compile(r"[《「]([^》」]{2,16})[》」]")
_NEWS_NOT_NAME = {"ai", "app", "api", "up", "vs", "ceo", "cpu", "gpu", "ip", "pro", "max", "plus", "agent", "flash", "llm"}


def news_names(text: str) -> set[str]:
    """Product / work names in a headline: "gpt-ada", "k3.2", 《鸣潮》."""
    names = {m.group().lower() for m in _NEWS_NAME.finditer(text or "")}
    return {n for n in names if len(n) >= 2 and n not in _NEWS_NOT_NAME} | set(_NEWS_BOOK.findall(text or ""))


def news_candidates(fps: list[Fp]) -> tuple[list[tuple[Fp, Fp, list[str]]], list[tuple[Fp, Fp, list[str]]]]:
    """market_candidates plus the pairs that share a product name: GPT-Ada was in nine cards, too many for
    MK_WORD_DF, in nine wordings, and not one pair of them had been judged."""
    judge, auto = market_candidates(fps)
    have = {frozenset((a.id, b.id)) for a, b, _ in judge}
    by: dict[str, list[Fp]] = defaultdict(list)
    for f in fps:
        for n in f.names:
            by[n].append(f)
    for name, its in by.items():
        if len(its) > NEWS_NAME_DF:
            continue
        for i, a in enumerate(its):
            for b in its[i + 1:]:
                k = frozenset((a.id, b.id))
                if k not in have and _hours(a, b) <= NEWS_NAME_HOURS and not _other_tickers(a, b):
                    have.add(k)
                    judge.append((a, b, [f"同名 {name}"]))
    return judge, auto


def _post(i: dict) -> tuple:
    """A market post: its URL is a quote / coin page that carries a new post every day."""
    return i.get("url"), i.get("title"), str(i.get("published_at"))[:19]


def _other_tickers(a: Fp, b: Fp) -> bool:
    """Both name tickers and none match (by full name or first word: "gala bridge" ~ "gala")."""
    if not a.tickers or not b.tickers:
        return False
    return not ({*a.tickers, *map(_first_word, a.tickers)} & {*b.tickers, *map(_first_word, b.tickers)})


# One card's posts all sit in the other's: an old rolling-window card (one ticker's 48h window keyed by its
# first day) or a title cluster that took in several releases (US and UK retail sales). Shown the post lists,
# the judge answers "B's post is in A, so same" even when A is about something else: such pairs are judged on
# title, Chinese headline and summary only.
CONTAINED = "一张卡的帖子全部在另一张里"


def contained(a: Fp, b: Fp) -> bool:
    return bool(a.posts) and bool(b.posts) and (a.posts <= b.posts or b.posts <= a.posts)


def market_candidates(fps: list[Fp]) -> tuple[list[tuple[Fp, Fp, list[str]]], list[tuple[Fp, Fp, list[str]]]]:
    """(pairs for the judge, pairs that link without it: none so far, every market pair is judged)."""
    n = max(1, len(fps))
    df: dict[str, int] = defaultdict(int)
    wdf: dict[str, int] = defaultdict(int)
    for f in fps:
        for g in f.grams:
            df[g] += 1
        for w in f.words:
            wdf[w] += 1
    common = max(25, n // 100)
    idf = lambda g: math.log(n / df[g])
    rare = {f.id: {g for g in f.grams if df[g] <= common} for f in fps}

    def sim(a: Fp, b: Fp) -> float:
        x, y = rare[a.id], rare[b.id]
        if not x or not y:
            return 0.0
        inter = sum(idf(g) for g in x & y)
        return inter / (sum(idf(g) for g in x | y) or 1)

    blocks: dict[str, list[int]] = defaultdict(list)
    for i, f in enumerate(fps):
        for k in {*("g" + g for g in rare[f.id]), *("t" + t for t in f.tickers),
                  *("w" + w for w in f.words if wdf[w] <= MK_WORD_DF)}:
            blocks[k].append(i)
    seen: set[tuple[int, int]] = set()
    judge, auto = [], []
    for idx in blocks.values():
        if len(idx) > MK_BLOCK:
            continue
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                i, j = idx[x], idx[y]
                if (i, j) in seen:
                    continue
                seen.add((i, j))
                a, b = fps[i], fps[j]
                if _hours(a, b) > MARKET_HOURS or _other_tickers(a, b):
                    continue
                s, out = sim(a, b), []
                if contained(a, b):
                    out.append(CONTAINED)
                if a.tickers & b.tickers:
                    out.append("同一标的 " + "、".join(sorted(a.tickers & b.tickers)[:2]))
                if s >= MK_SIM:
                    out.append(f"标题/概要相似 {s:.2f}")
                elif s >= MK_SIM_LOW:
                    if nums := a.nums & b.nums:
                        out.append(f"相似 {s:.2f} + 同数字 {'、'.join(sorted(nums)[:2])}")
                    elif len([g for g in rare[a.id] & rare[b.id] if df[g] <= MK_RARE_DF]) >= 2:
                        out.append(f"相似 {s:.2f} + 罕见词")
                words = {w for w in a.words & b.words if wdf[w] <= MK_WORD_DF}
                usd = any(abs(x - y) <= 0.1 * max(x, y) for x in a.usd for y in b.usd)
                # one capitalised word is often just English ("Market", "Michigan"): it needs a matching amount
                if words and (usd or (len(words) >= 2 and s >= MK_SIM_LOW / 2)):
                    out.append(f"同名 {'、'.join(sorted(words)[:2])}" + (" + 金额相近" if usd else ""))
                if out:
                    judge.append((a, b, out))
    return judge, auto


SYSTEM = ("You are a strict deduplication checker for a lead feed. Answer only with JSON. Always reason in "
          "Simplified Chinese. 宁可判不同，也不要把两件不同的事判成一件。")
PROMPT = """下面两条情报是不是在讲同一个具体故事？

「同一个故事」= 同一个产品/项目/人/公司的同一件事：同一次发布、同一个收入数字或里程碑、同一个事件，只是不同的人、不同来源在转述（转发、视频剪辑、新闻稿、搬运）。

以下都算「不同」（same=false）：
- 同一品类的不同产品（两个不同的目录站、两个不同的 AI 工具），哪怕收入数字接近；
- 同一厂商（OpenAI、Google、Anthropic…）的不同产品、不同功能或不同事件；
- 同一产品的不同阶段（预约/预售 vs 开售、发布 vs 几个月后的收入、两次不同的更新或版本）；
- 同一个人做的不同产品；
- 只是话题相近、观点相近、都在讲某种趋势。
看不出是不是同一个具体对象时，判 false。

【情报 A】
{a}

【情报 B】
{b}

只输出 JSON：
{{"object_a": "A 讲的具体对象（产品/人/公司/事件名）", "object_b": "B 讲的具体对象",
"same_object": true/false, "same_event": true/false, "different_stage": true/false,
"confidence": 0-100, "story": "如果是同一个故事，用一句中文说是哪个故事；否则空", "reason": "一句中文理由"}}"""


MARKET_SYSTEM = ("You are a strict deduplication checker for a news / market-event feed. Answer only with JSON. "
                 "Always reason in Simplified Chinese. 宁可判不同，也不要把两件不同的事判成一件。")
MARKET_RULES = {
    "cn": "这是国内热榜/快讯板块：同一条新闻会出现在微博、头条、百度、抖音、知乎、B 站等多个热榜和财经快讯里，标题措辞各不相同。",
    "stocks": "这是股票事件板块：同一家公司的同一件事会出现在公告、行情异动、停复牌、电报快讯里，也会因扫描窗口滑动被拆成两天两张。",
    "crypto": "这是加密货币板块：同一个币/协议的同一件事会出现在新闻、链上数据、交易所公告、热搜榜里，也会因扫描窗口滑动被拆成两天两张。",
}
MARKET_PROMPT = """下面两条情报是不是同一件事？{rules}

「同一件事」= 同一个对象（公司/股票/币/协议/人/地点）的同一个具体事件或同一条消息，只是来源不同、热榜不同、措辞不同，或者同一条数据异动被连续几次重复播报（数字因统计窗口略有变化，但还是那一次跳变，比如锁仓额都是 3000 万美元、涨幅从 +1936% 变成 +1835%）。对这件事的问答/讨论帖（「如何看待……」）与它本身的报道算同一件事。

以下都算「不同」（same=false）：
- 同一对象的不同事件或同一事件链的不同环节：先暴涨 vs 后停牌，被黑 vs 后来的赔付/调查结论，调查结果 vs 召回 vs 官方回应/致歉 vs 媒体评论 vs 后续处罚/刑事措施，预告 vs 正式公布；
- 同一对象不同日期的独立消息：每天的热搜排名、每日涨跌、不同交易日/时段的行情（开盘 vs 收盘）、新一轮的数据异动（数值是新的一轮，比如 +42%/2.04 亿 之后的 +25%/2.17 亿）；
- 同类事情的不同对象：不同公司的同类公告、不同币的同类异动、不同国家或地区的同一指标；
- 行情/经济数据快讯：对象、时间点或数值任一不同就是不同；
- 只是话题相同（都在讲某次寒潮、某个政策、某起案件），但各自报道的是不同的具体新闻。
一张情报里可能混着不同日期的几条消息：比较的是两张情报的标题和中文概要讲的那件事。B 的某条消息也出现在 A 的列表里，不能说明是同一件事；同一句话隔天再次出现（「某地又发生一起事件」「再次涨停」）可能是新的一次。
看不出是不是同一件事时，判 false。

【情报 A】
{a}

【情报 B】
{b}

只输出 JSON：
{{"object_a": "A 讲的具体对象和事件", "object_b": "B 讲的具体对象和事件",
"same_object": true/false, "same_event": true/false, "different_stage": true/false,
"confidence": 0-100, "story": "如果是同一件事，用一句中文说是哪件事；否则空", "reason": "一句中文理由"}}"""


NEWS_SYSTEM = ("You group a hot-topic feed so that a reader sees each topic once. Answer only with JSON. "
               "Always reason in Simplified Chinese.")
NEWS_PROMPT = """下面两张卡片要不要并成一张？{rules}读者不想把同一个热点看好几遍。

「同一个热点」= 由同一件具体的事引起：同一次发布、同一个版本更新、同一项收费或政策、同一起事件、同一份报告或数据。下面这些都算同一个热点（same_topic=true）：
- 不同平台、不同措辞的报道，对它的提问、讨论、吐槽、评价、实测、教程、解读；
- 当事方的回应、后续进展，事情里的不同侧面（排队多久 / 黄牛价多少 / 跑腿费多贵；谁能用 / 能力多强 / 利好谁）；
- 先是没点名的说法（「某车企方向盘加热要收费」），后来点了名，时间相近、情节对得上；
- 不同作者就同一个新产品、同一个版本各自发的视频或文章。

下面这些不是同一个热点（same_topic=false）：
- 只是同一家公司、同一个行业、同一个人，但事情不同（DeepSeek 宕机 / DeepSeek 收费；A 公司发新模型 / B 公司发新模型）；
- 同类事情的不同对象（两部不同的剧、两款不同的车、两家公司各自的融资）；
- 每天都有的行情、天气、榜单的不同日期；
- 一张是早报、周报、盘前要闻这类一次讲很多条新闻的汇总，另一张只讲其中一条。

【卡片 A】
{a}

【卡片 B】
{b}

只输出 JSON：
{{"object_a": "A 由哪件事引起", "object_b": "B 由哪件事引起", "digest": true/false（任意一张是多条新闻的汇总）,
"same_topic": true/false, "confidence": 0-100, "story": "如果是同一个热点，用一句中文说是什么；否则空", "reason": "一句中文理由"}}"""


def confirm(a: Fp, b: Fp, call: Callable[..., str] | None = None, board: str = "tech",
            brief: bool = False) -> dict[str, Any] | None:
    """The judge's answer for one pair, or None on failure (asked again next run)."""
    from . import llm
    call = call or llm._call
    if board == "tech":
        prompt, system = PROMPT.format(a=a.material[:1800], b=b.material[:1800]), SYSTEM
    else:
        ma, mb = (a.brief, b.brief) if brief else (a.material, b.material)
        prompt = MARKET_PROMPT.format(rules=MARKET_RULES.get(board, ""), a=ma[:1500], b=mb[:1500])
        system = MARKET_SYSTEM
        if is_news(board):
            rules = MARKET_RULES["cn"] if board == "cn" else "这是按关键词订阅的资讯板块：同一条新闻会被多家媒体各写一遍。"
            prompt, system = NEWS_PROMPT.format(rules=rules, a=ma[:1500], b=mb[:1500]), NEWS_SYSTEM
    try:
        raw = call(prompt, system=system, max_tokens=400)
    except Exception as e:
        log.warning("story pair %s/%s: %s", a.id, b.id, str(e)[:120])
        return None
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        from .markets import loads_lenient
        data = loads_lenient(raw)
    if not isinstance(data, dict) or ("same_topic" if is_news(board) else "same_object") not in data:
        return None
    try:
        conf = int(float(data.get("confidence") or 0))
    except (TypeError, ValueError):
        conf = 0
    yes = lambda k: data.get(k) is True or str(data.get(k)).lower() == "true"
    same = yes("same_object") and yes("same_event") and not yes("different_stage")
    if is_news(board):
        same = yes("same_topic") and not yes("digest")
    return {"same": same, "judged_same": same, "confidence": conf,
            "story": str(data.get("story") or "")[:200],
            "reason": f"{data.get('object_a') or '?'} / {data.get('object_b') or '?'}：{str(data.get('reason') or '')[:260]}"}


class Stories:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            if col not in {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        # The keys had no board in them, and a keyword board holds the same URLs as tech / cn: a pair or link of one
        # board would have replaced the other's.
        for table in ("story_pairs", "story_links"):
            info = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            if any(r[1] == "board" and r[5] for r in info):
                continue
            cols = ", ".join(r[1] for r in info)
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE") if not self.conn.in_transaction else None
                self.conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
                self.conn.execute(next(q for q in SCHEMA.split(";") if f"EXISTS {table} " in q))
                self.conn.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {table}_old")
                self.conn.execute(f"DROP TABLE {table}_old")
        self.conn.commit()

    # ── links used by cluster() / re-applied after market runs ──
    def links(self, board: str = "tech") -> dict[str, str]:
        """member key → anchor key."""
        return dict(self.conn.execute("SELECT member, anchor FROM story_links WHERE board=?", (board,)))

    def _pairs(self, board: str) -> dict[tuple[str, str], sqlite3.Row | tuple]:
        return {(r[0], r[1]): r for r in self.conn.execute(
            "SELECT a, b, same, confidence, judged_same, signals, rule FROM story_pairs WHERE board=?", (board,))}

    # ── one pass over the stored events of the last STORY_DAYS on one board ──
    def run(self, now: datetime, board: str = "tech", call: Callable[..., str] | None = None,
            max_calls: int = MAX_CALLS, judge: bool = True) -> dict[str, int]:
        from . import llm
        stats = {"events": 0, "candidates": 0, "asked": 0, "failed": 0, "confirmed": 0, "auto": 0, "merged": 0}
        rows = self.conn.execute(
            "SELECT id, canonical_key, title, score, items_json, llm_json, first_seen FROM events"
            " WHERE board=? AND merged_into IS NULL AND canonical_key NOT LIKE 'topic:%' AND first_seen >= ?",
            (board, (now - timedelta(days=STORY_DAYS)).isoformat())).fetchall()
        auto: list[tuple[Fp, Fp, list[str]]] = []
        if board == "tech":
            urls = {i.get("url") for r in rows for i in json.loads(r["items_json"])}
            texts: dict[str, str] = {}
            for u, t in self.conn.execute("SELECT url, text FROM raw_items WHERE url IN (SELECT value FROM json_each(?))",
                                          (json.dumps(sorted(u for u in urls if u)),)):
                if len(t or "") > len(texts.get(u, "")):
                    texts[u] = t or ""
            stop, boiler = _vendor_words(), boilerplate(rows, texts)
            fps = [f for f in (fingerprint(r, texts, stop, boiler) for r in rows) if f.n_items <= STORY_MAX_ITEMS]
            cands = candidates(fps)
        else:
            fps = [f for f in map(market_fingerprint, rows) if f.n_items <= (NEWS_MAX_ITEMS if is_news(board) else STORY_MAX_ITEMS)]
            cands, auto = (news_candidates if is_news(board) else market_candidates)(fps)
        stats["events"], stats["candidates"] = len(fps), len(cands) + len(auto)
        pairs = self._pairs(board)
        decided = {k: bool(r[2]) for k, r in pairs.items()}
        key = lambda a, b: tuple(sorted((a.key, b.key)))

        def ask(a: Fp, b: Fp, s: list[str]) -> bool:
            r = pairs.get(key(a, b))
            if r is None:
                return True
            if is_news(board):
                return not r[2] and r[6] != NEWS_RULE
            # a pair judged before the repost rule existed, under the stricter bar: the judge is asked again
            return not r[2] and r[4] is None and REPOST_MIN <= (r[3] or 0) < CONFIRM_MIN \
                and any(x.startswith("同一作者重发") for x in s)

        todo = [(a, b, s) for a, b, s in cands if ask(a, b, s)]
        todo.sort(key=lambda t: -max(t[0].score, t[1].score))  # the feed's top first
        todo = todo[:max_calls] if judge and (call or llm.configured()) else []
        answers = llm.pmap(lambda t: confirm(t[0], t[1], call, board, brief=CONTAINED in t[2]), todo) if todo else []
        stamp = now.isoformat()
        sql = ("INSERT OR REPLACE INTO story_pairs (a, b, same, confidence, story, reason, signals, model, created_at,"
               " board, judged_same, rule) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
        rule = NEWS_RULE if is_news(board) else None
        with self.conn:
            for a, b, s in auto:
                if key(a, b) not in pairs:
                    self.conn.execute(sql, (*key(a, b), 1, 100, "", s[0], json.dumps(s, ensure_ascii=False), "rule",
                                            stamp, board, 1, rule))
                    decided[key(a, b)] = True
                    stats["auto"] += 1
            for (a, b, s), ans in zip(todo, answers):
                if ans is None:
                    stats["failed"] += 1
                    continue
                stats["asked"] += 1
                need = REPOST_MIN if any(x.startswith("同一作者重发") for x in s) else NEWS_CONFIRM_MIN if rule else CONFIRM_MIN
                same = ans["same"] and ans["confidence"] >= need
                self.conn.execute(sql, (*key(a, b), int(same), ans["confidence"], ans["story"], ans["reason"],
                                        json.dumps(s, ensure_ascii=False), os.environ.get("FS_LLM_MODEL", ""), stamp,
                                        board, int(ans["judged_same"]), rule))
                decided[key(a, b)] = same
                stats["confirmed"] += same
        stats["merged"] = self.apply({f.key: f for f in fps}, decided, now, board)
        return stats

    def apply(self, fps: dict[str, Fp], decided: dict[tuple[str, str], bool], now: datetime,
              board: str = "tech") -> int:
        """Confirmed pairs → groups → anchor; members get merged_into and their posts go to the anchor."""
        parent: dict[str, str] = {}

        def find(k: str) -> str:
            parent.setdefault(k, k)
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        links = self.links(board)
        for m, a in links.items():
            parent[find(m)] = find(a)
        # New confirmations join groups most confident first, never two groups with a pair inside them that
        # the judge called different (A~B and B~C do not make A~C when A/C was judged apart). Links already
        # made are kept as they are.
        comp: dict[str, set[str]] = defaultdict(set)
        for k in list(parent):
            comp[find(k)].add(k)
        apart = {(a, b) for a, b in self.conn.execute(
            "SELECT a, b FROM story_pairs WHERE board=? AND judged_same=0 AND (? IS NULL OR rule=?)",
            (board, *[NEWS_RULE if is_news(board) else None] * 2))}
        conf = {(a, b): c or 0 for a, b, c in self.conn.execute(
            "SELECT a, b, confidence FROM story_pairs WHERE board=?", (board,))}
        known = set(fps) | set(links) | set(links.values())
        for k1, k2 in sorted((k for k, same in decided.items() if same), key=lambda k: (-conf.get(k, 0), k)):
            if k1 not in known or k2 not in known or find(k1) == find(k2):
                continue
            g1, g2 = comp[find(k1)] or {k1}, comp[find(k2)] or {k2}
            if any(tuple(sorted((x, y))) in apart for x in g1 for y in g2):
                continue
            r1, r2 = find(k1), find(k2)
            parent[r2] = r1
            comp[r1] = g1 | g2
            comp.pop(r2, None)
        groups: dict[str, list[str]] = defaultdict(list)
        for k in list(parent):
            groups[find(k)].append(k)
        # tech posts are one per URL; a market URL is a quote / coin page that carries a new post every day
        ident = (lambda i: i.get("url")) if board == "tech" else _post
        merged = 0
        stamp = now.isoformat()
        for keys in groups.values():
            if len(keys) < 2:
                continue
            rows = {r["canonical_key"]: r for r in self.conn.execute(
                "SELECT id, canonical_key, score, items_json, llm_json, merged_into FROM events WHERE canonical_key IN"
                " (SELECT value FROM json_each(?)) AND board=?", (json.dumps(keys), board))}
            if len(rows) < 2:
                continue
            old = {links[k] for k in keys if k in links} & set(rows)
            anchor = next(iter(old)) if len(old) == 1 else max(rows, key=lambda k: (
                rows[k]["merged_into"] is None, bool(rows[k]["llm_json"] and json.loads(rows[k]["llm_json"]).get("headline_zh")),
                rows[k]["score"], len(json.loads(rows[k]["items_json"])), k))
            a = rows[anchor]
            items = json.loads(a["items_json"])
            have = {ident(i) for i in items}
            with self.conn:
                for k, r in rows.items():
                    if k == anchor:
                        continue
                    self.conn.execute("INSERT OR REPLACE INTO story_links (member, anchor, created_at, board)"
                                      " VALUES (?,?,?,?)", (k, anchor, stamp, board))
                    if r["merged_into"] != a["id"]:
                        merged += 1
                    self.conn.execute("UPDATE events SET merged_into=? WHERE id=?", (a["id"], r["id"]))
                    for it in json.loads(r["items_json"]):
                        if ident(it) not in have:
                            have.add(ident(it))
                            items.append(it)
                items.sort(key=lambda i: str(i.get("published_at") or ""))
                self.conn.execute("UPDATE events SET items_json=? WHERE id=?",
                                  (json.dumps(items, ensure_ascii=False), a["id"]))
        return merged

    def release_grown(self, board: str, events: Iterable) -> int:
        """Members this run built with a post their anchor does not hold have grown since the judge saw them
        (a hot-list entry picked up another headline, a ticker's day got another filing): unlink them and
        forget their judged pairs, so the judge looks again at what they hold now instead of the anchor card
        silently taking in news nobody compared."""
        links = self.links(board)
        hit = [ev for ev in events if ev.canonical_key in links]
        if not hit:
            return 0
        held: dict[str, set] = {}
        for k, items_json in self.conn.execute(
                "SELECT canonical_key, items_json FROM events WHERE board=? AND canonical_key IN (SELECT value FROM json_each(?))",
                (board, json.dumps(sorted({links[ev.canonical_key] for ev in hit})))):
            held[k] = {_post(i) for i in json.loads(items_json)}
        grown = [ev.canonical_key for ev in hit
                 if not {_post(it.model_dump(mode="json", include={"url", "title", "published_at"})) for it in ev.items}
                 <= held.get(links[ev.canonical_key], set())]
        with self.conn:
            for k in grown:
                self.conn.execute("DELETE FROM story_links WHERE member=? AND board=?", (k, board))
                self.conn.execute("DELETE FROM story_pairs WHERE board=? AND (a=? OR b=?)", (board, k, k))
        return len(grown)

    def reapply(self, board: str, now: datetime) -> int:
        """After a market run saved its events: members it built again are hidden again (saving cleared their
        mark) and their new posts go to the anchor; the anchor gets back the posts saving overwrote."""
        return self.apply({}, {}, now, board)


def story_backlog(fresh_keys: Iterable[str], older: list, links: dict[str, str], key_of: Callable) -> list:
    """Posts from before the scan window whose event is story-linked to an event in the window."""
    groups: dict[str, set[str]] = defaultdict(set)
    for m, a in links.items():
        groups[a] |= {a, m}
    want: set[str] = set()
    fresh = set(fresh_keys)
    for keys in groups.values():
        if keys & fresh:
            want |= keys - fresh
    return [it for it in older if key_of(it) in want] if want else []
