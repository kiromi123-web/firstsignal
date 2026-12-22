"""Emergent topics: product names nobody hard-coded ("Skydive"), found from cross-source bursts.

A term becomes a topic when, inside the recent window, it
  * looks like a proper noun (capitalised mid-sentence in English, or a Latin name inside Chinese text),
  * is not a common / generic word, vendor, platform or ticker,
  * shows up in items from >= MIN_SOURCES distinct sources and >= MIN_ITEMS items,
  * was rare in the baseline (the BASELINE_DAYS before the window), relative to item volume.

Promoted topics are persisted (emergent_topics table) so later items keep merging after the burst is
part of the baseline. Vendor attribution comes from adjacency ("OpenAI Skydive", "OpenAI 推出 Skydive");
terms that mostly appear next to a stronger topic ("Freefall – alternative to OpenAI Skydive") are
satellites of it, not topics of their own.

A second, separate way in: the name of a repo the GitHub sources flagged as hot, corroborated by posts over
a week (repo_topics.py). Such a topic carries its repo in `stats` and is stored in the same table.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from .storage import Store

log = logging.getLogger("firstsignal.emergent")

WINDOW_HOURS = 48
BASELINE_DAYS = 14
MIN_SOURCES = 3
MIN_ITEMS = 6
MIN_SHARE = 0.001  # and >= 0.1% of the window's items (a full baseline makes the ratio test easy)
BURST_RATIO = 5.0  # recent share of items must be >= 5x the baseline share
PROPER_MIN = 0.6  # share of informative occurrences that look like a name
ACTIVE_DAYS = 10  # persisted topics keep merging this long after their last mention
SATELLITE_SHARE = 0.6  # >= this share of a term's items also name a stronger topic → satellite
REPO_STATS = ("repo", "homepage", "desc", "vocab", "rule")  # a project topic's stats (repo_topics.py); a burst re-detection keeps them

SCHEMA = """
CREATE TABLE IF NOT EXISTS emergent_topics (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, vendor TEXT, region_locked INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, stats_json TEXT
);
"""

# vendors that do not serve mainland China directly → their new products imply an access barrier
LOCKED_VENDORS = {"OpenAI", "Anthropic", "Google", "xAI"}
VENDOR_ALIASES: dict[str, str] = {
    "openai": "OpenAI", "chatgpt": "OpenAI", "gpt": "OpenAI", "codex": "OpenAI", "sora": "OpenAI", "oai": "OpenAI",
    "anthropic": "Anthropic", "claude": "Anthropic",
    "google": "Google", "gemini": "Google", "deepmind": "Google", "谷歌": "Google",
    "xai": "xAI", "grok": "xAI", "musk": "xAI",
    "meta": "Meta", "microsoft": "Microsoft", "copilot": "Microsoft", "微软": "Microsoft",
    "apple": "Apple", "苹果": "Apple", "nvidia": "Nvidia", "英伟达": "Nvidia",
    "deepseek": "DeepSeek", "alibaba": "Alibaba", "qwen": "Alibaba", "阿里": "Alibaba", "通义": "Alibaba",
    "bytedance": "ByteDance", "doubao": "ByteDance", "字节": "ByteDance", "豆包": "ByteDance",
    "tencent": "Tencent", "腾讯": "Tencent", "baidu": "Baidu", "百度": "Baidu",
    "mistral": "Mistral", "perplexity": "Perplexity", "cursor": "Cursor", "midjourney": "Midjourney",
}
_VENDOR_RE = re.compile("|".join(sorted((re.escape(k) for k in VENDOR_ALIASES), key=len, reverse=True)), re.I)

# Common / generic words. Capitalisation and the baseline catch most of the rest; this list matters most
# on a young database (thin baseline) and for capitalised generic tech words.
COMMON = set("""
a about above after again against all almost also always am among an and another any anyone anything are
around as at away back be because been before being below best better between big both but by can cannot
could day days did do does doing done down during each early either else even ever every everyone
everything few first for from full get gets getting give go goes going gone good got great had has have
having he her here hers him his how however i if in into is it its itself just last least less let lets
like little long look lot lots made make makes making many may me might more most much must my myself
need needs never new next no nobody none nor not nothing now of off often oh ok okay old on once one only
or other others our out over own part per please put quite rather real really right same see seen she
should since so some someone something soon still such sure take than thank thanks that the their them
then there these they thing things think this those though through thus till to today together tomorrow
too top toward under until up upon us use used uses using very via want wants was way ways we well were
what whatever when where whether which while who whole whom whose why will with within without would yes
yet you your yours yourself yesterday tonight week weeks month months year years hour hours minute minutes
time times people person man men woman women world life home work works working job jobs team guy guys
here's it's i'm don't can't won't isn't didn't doesn't that's what's there's let's you're we're they're
i've i'll i'd you've we've
show ask tell meet introducing introduce introduces announcing announce announces announced launch launches
launched launching release releases released releasing update updates updated new news latest now live
open opens opened source sources closed free paid pro plus max mini ultra lite premium basic business
enterprise team teams personal edition version beta alpha preview early access available availability
video videos image images photo photos audio voice music sound text chat chats talk talks call calls
model models agent agents agentic assistant assistants tool tools app apps application applications api apis
code coding coder developer developers dev devs build builds built building builder maker
software hardware computer computers device devices desktop laptop phone phones mobile web website site
browser server servers cloud data database file files search engine platform platforms service services
product products feature features demo demos test tests testing tested benchmark benchmarks review reviews
guide tutorial tips tricks list lists thread threads post posts blog article paper papers report reports
study research science tech technology technologies startup startups company companies market markets
money price prices pricing cost costs plan plans subscription subscriptions tier tiers
ai a.i agi llm llms gpu gpus cpu cpus ui ux os ide sdk cli mcp rag ml nlp vr ar xr iot saas
mac macos macbook imac iphone ipad ios android windows linux ubuntu chrome firefox safari edge
github gitlab reddit twitter youtube tiktok instagram facebook whatsapp telegram discord slack notion
google apple microsoft meta amazon aws azure nvidia intel amd samsung huawei xiaomi tesla spacex netflix
openai anthropic deepmind xai mistral perplexity cursor midjourney nous hugging huggingface
chatgpt gpt claude gemini grok sora codex veo deepseek kling qwen llama doubao copilot
python rust javascript typescript java golang ruby swift kotlin html css sql react node docker kubernetes
monday tuesday wednesday thursday friday saturday sunday january february march april may june july
august september october november december christmas xmas
us usa uk eu china chinese america american europe european japan india russia canada english
hn yc ceo cto cfo vc ipo etf sec fda
breaking official officially finally first second third final major huge massive insane crazy amazing
incredible awesome cool wow lol omg wtf
vs versus inside behind against beyond across upgrade upgrades fast faster fastest slow speed smart smarter
better worse best worst simple easy hard local global native realtime real-time
one two three four five six seven eight nine ten hundred thousand million billion
alternative alternatives clone clones replacement fork forks repo repos project projects library framework
""".split())

ALT_RE = re.compile(r"open[- ]?source|\boss\b|alternative|clone|reimplement|replica|recreat|libre|平替|开源|复刻",
                    re.I)
ZH_SOURCES = {"douyin_hot", "zhihu_hot", "v2ex", "bilibili_hot", "weibo_hot", "baidu_hot", "toutiao_hot",
              "juejin_hot", "linuxdo", "cn_tech_news", "thepaper_hot", "xiaohongshu", "36kr", "sspai"}
SKIP_BOARDS = {"stocks", "crypto"}  # tickers and coin names are not products

_CJK = re.compile(r"[㐀-鿿　-〿＀-￯]")
_URL = re.compile(r"https?://\S+|\b\w+\.(?:com|ai|io|co|dev|app|org|net)\b\S*|[@#$][\w-]+")
# Latin name tokens; CJK may touch them ("Skydive有多强") but accented letters may not ("jalapeño")
_WORD = re.compile(r"(?<![^\W_\u3400-\u9fff])[A-Za-z][A-Za-z0-9]{2,}(?![^\W_\u3400-\u9fff])")
_GH_PREFIX = re.compile(r"^[\w.-]+/[\w.-]+:\s*")  # "owner/repo: description"


@dataclass
class EmergentTopic:
    key: str
    name: str
    vendor: str | None = None
    region_locked: bool = False
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    stats: dict = field(default_factory=dict)

    @property
    def repo(self) -> str | None:
        """"owner/repo" when the topic is a project's name vouched for by its hot repo (repo_topics.py)."""
        return self.stats.get("repo") or None

    @property
    def pattern(self) -> re.Pattern:
        words = [re.escape(w) for w in self.key.split("-")]
        return re.compile(r"(?<![A-Za-z0-9])" + r"[\s\-]?".join(words) + r"(?![A-Za-z0-9])", re.I)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def clean_title(title: str) -> str:
    return _URL.sub(" ", _GH_PREFIX.sub("", title or ""))


def _family_spans(text: str) -> list[tuple[int, int]]:
    from .topics import family_spans
    return family_spans(text)


def candidates(title: str) -> list[tuple[str, str, int, int]]:
    """(lower key, surface form, start, end) for every name-like Latin token (and adjacent name pairs)."""
    text = clean_title(title)
    spans = _family_spans(text)
    toks = []
    for m in _WORD.finditer(text):
        w = m.group(0)
        lw = w.lower()
        if lw in COMMON or lw in VENDOR_ALIASES or lw.isdigit():
            continue
        if w.isupper() and len(w) <= 5:  # acronyms / tickers (NBA, NVDA, CEO)
            continue
        if any(a <= m.start() < b for a, b in spans):  # part of "GPT-6.3 Astra": a known family owns it
            continue
        toks.append((lw, w, m.start(), m.end()))
    out = list(toks)
    for (a, wa, sa, ea), (b, wb, sb, eb) in zip(toks, toks[1:]):
        if wa[0].isupper() and wb[0].isupper() and text[ea:sb] in (" ", "-") and not _CJK.search(text[ea:sb]):
            out.append((f"{a}-{b}", f"{wa} {wb}", sa, eb))
    return out


def _title_case(text: str) -> bool:
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z']+", text) if len(w) >= 4]
    return len(words) >= 2 and sum(w[0].isupper() for w in words) / len(words) >= 0.7


def _proper_vote(text: str, start: int, end: int, surface: str) -> int | None:
    """+1 looks like a name here, 0 looks like an ordinary word, None uninformative."""
    if _CJK.search(text):
        return 1  # a Latin word inside Chinese text is almost always a name
    if not text[:start].strip(" \"'“”‘’([-–—:") or _title_case(text):
        return None  # sentence start / Title Case Headline
    return 1 if surface[0].isupper() else 0


@dataclass
class _Acc:
    items: set = field(default_factory=set)
    sources: set = field(default_factory=set)
    surfaces: Counter = field(default_factory=Counter)
    votes: list = field(default_factory=list)
    vendors: Counter = field(default_factory=Counter)
    first: datetime | None = None
    zh: set = field(default_factory=set)
    alts: set = field(default_factory=set)


def _rows(conn: sqlite3.Connection, since: datetime, until: datetime) -> list[tuple]:
    # hot-repo items (sources/github.py) are our own headline about a repo, written in Chinese around its
    # name: counted here they would vote for the very names repo_topics.py is meant to check separately
    return conn.execute(
        """SELECT source, external_id, title, published_at, json_extract(metrics, '$.board'), url
           FROM raw_items WHERE published_at >= ? AND published_at < ?
           AND NOT (source = 'github' AND external_id LIKE '%#hot-%')""",
        (since.astimezone(timezone.utc).isoformat(), until.astimezone(timezone.utc).isoformat())).fetchall()


def _vendor_before(text: str, start: int) -> str | None:
    """Vendor named right before the term: "OpenAI Skydive", "OpenAI's Skydive", "OpenAI 推出 Skydive"."""
    before = text[max(0, start - 14):start]
    hits = list(_VENDOR_RE.finditer(before))
    if not hits:
        return None
    m = hits[-1]
    if m.group(0).isascii() and m.start() > 0 and before[m.start() - 1].isalnum():
        return None
    return VENDOR_ALIASES[m.group(0).lower()]


def detect(rows: Iterable[tuple], base_rows: Iterable[tuple]) -> dict[str, EmergentTopic]:
    """Burst terms in `rows` (source, id, title, published_at, board, url) vs `base_rows`."""
    acc: dict[str, _Acc] = defaultdict(_Acc)
    recent_n = 0
    seen_titles: set[str] = set()
    for source, ext_id, title, published, board, url in rows:
        if board in SKIP_BOARDS:
            continue
        norm = re.sub(r"\W+", " ", (title or "").lower()).strip()
        if not norm or norm in seen_titles:  # cross-posted duplicates count once
            continue
        seen_titles.add(norm)
        recent_n += 1
        text = clean_title(title)
        ts = _aware(datetime.fromisoformat(published)) if isinstance(published, str) else _aware(published)
        for key, surface, s, e in candidates(title):
            a = acc[key]
            a.items.add((source, ext_id))
            a.sources.add(source)
            a.surfaces[surface] += 1
            v = _proper_vote(text, s, e, surface)
            if v is not None:
                a.votes.append(v)
            if (vend := _vendor_before(text, s)):
                a.vendors[vend] += 1
            a.first = ts if a.first is None or ts < a.first else a.first
            if source in ZH_SOURCES or _CJK.search(title or ""):
                a.zh.add(source)
            if ALT_RE.search(title or ""):
                a.alts.add(url or f"{source}:{ext_id}")

    min_items = max(MIN_ITEMS, MIN_SHARE * recent_n)
    cands = {k: a for k, a in acc.items()
             if len(a.items) >= min_items and len(a.sources) >= MIN_SOURCES}
    if not cands:
        return {}
    base_n = 0
    base_counts: Counter = Counter()
    for source, _, title, _, board, _ in base_rows:
        if board in SKIP_BOARDS:
            continue
        base_n += 1
        base_counts.update({k for k, *_ in candidates(title)} & cands.keys())

    out: dict[str, EmergentTopic] = {}
    for k, a in cands.items():
        if not a.votes or sum(a.votes) / len(a.votes) < PROPER_MIN or len(a.votes) < 3:
            continue
        recent_share = len(a.items) / max(recent_n, 1)
        base_share = (base_counts[k] + 1) / (base_n + 100)
        if recent_share < BURST_RATIO * base_share:
            continue
        name = max(a.surfaces, key=lambda s: (a.surfaces[s], s[0].isupper(), s))
        vendor, n = (a.vendors.most_common(1) or [(None, 0)])[0]
        if vendor and n < max(2, 0.15 * len(a.items)):
            vendor = None
        out[k] = EmergentTopic(
            key=k, name=name, vendor=vendor, region_locked=vendor in LOCKED_VENDORS, first_seen=a.first,
            stats={"items": len(a.items), "sources": sorted(a.sources), "zh_sources": sorted(a.zh),
                   "alts": len(a.alts), "base": base_counts[k]})
    return _drop_satellites(out, acc)


def _drop_satellites(found: dict[str, EmergentTopic], acc: dict[str, _Acc]) -> dict[str, EmergentTopic]:
    """Drop pairs whose word is a topic already, and terms that mostly ride on a stronger topic."""
    keys = sorted(found, key=lambda k: -len(acc[k].items))
    keep: dict[str, EmergentTopic] = {}
    for k in keys:
        if "-" in k and any(p in found for p in k.split("-")):
            continue
        mine = acc[k].items
        if any(len(mine & acc[p].items) >= SATELLITE_SHARE * len(mine) for p in keep):
            continue
        keep[k] = found[k]
    return keep


# persistence ---------------------------------------------------------------------------------------

def _conn(store: Store | sqlite3.Connection) -> sqlite3.Connection:
    conn = store.conn if isinstance(store, Store) else store
    conn.executescript(SCHEMA)
    return conn


def load_active(store: Store | sqlite3.Connection, now: datetime) -> dict[str, EmergentTopic]:
    conn = _conn(store)
    cutoff = (now - timedelta(days=ACTIVE_DAYS)).astimezone(timezone.utc).isoformat()
    out = {}
    for key, name, vendor, locked, first, last, stats in conn.execute(
            "SELECT key, name, vendor, region_locked, first_seen, last_seen, stats_json FROM emergent_topics "
            "WHERE last_seen >= ?", (cutoff,)):
        out[key] = EmergentTopic(key=key, name=name, vendor=vendor, region_locked=bool(locked),
                                 first_seen=datetime.fromisoformat(first), last_seen=datetime.fromisoformat(last),
                                 stats=json.loads(stats or "{}"))
    return out


def refresh(store: Store | sqlite3.Connection, now: datetime | None = None) -> dict[str, EmergentTopic]:
    """Detect new bursts, persist them, keep known topics alive while they are mentioned; return active."""
    now = _aware(now or datetime.now(timezone.utc))
    conn = _conn(store)
    start = now - timedelta(hours=WINDOW_HOURS)
    rows = _rows(conn, start, now + timedelta(minutes=5))
    base = _rows(conn, start - timedelta(days=BASELINE_DAYS), start)
    known = load_active(conn, now)
    found = detect(rows, base)
    # a known topic is never re-promoted as a satellite of itself; a new term riding on a known one is dropped
    for k in list(found):
        if k in known:
            continue
        pat = found[k].pattern
        mine = [r for r in rows if pat.search(clean_title(r[2]))]
        if any(sum(1 for r in mine if t.pattern.search(clean_title(r[2]))) >= SATELLITE_SHARE * len(mine)
               for t in known.values()):
            del found[k]
    ts = now.astimezone(timezone.utc).isoformat()
    with conn:
        for k, t in found.items():
            prev = known.get(k)
            vendor = t.vendor or (prev.vendor if prev else None)
            if prev is not None and prev.repo:  # a project topic that now also bursts stays tied to its repo
                t.stats = {**{s: prev.stats[s] for s in REPO_STATS if s in prev.stats}, **t.stats}
            conn.execute(
                """INSERT INTO emergent_topics (key, name, vendor, region_locked, first_seen, last_seen, stats_json)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET name=excluded.name,
                   vendor=excluded.vendor, region_locked=excluded.region_locked, last_seen=excluded.last_seen,
                   stats_json=excluded.stats_json""",
                (k, t.name, vendor, int(vendor in LOCKED_VENDORS),
                 (t.first_seen or now).astimezone(timezone.utc).isoformat(), ts,
                 json.dumps(t.stats, ensure_ascii=False)))
        for k, t in known.items():
            if k in found:
                continue
            if any(t.pattern.search(clean_title(r[2])) for r in rows):
                conn.execute("UPDATE emergent_topics SET last_seen=? WHERE key=?", (ts, k))
    # Project names: a hot repo's name, corroborated by posts over a week (repo_topics.py). The burst rule
    # above is untouched; a failure here must not cost the run its burst topics.
    try:
        from . import repo_topics
        projects, _ = repo_topics.corroborate(conn, now, known)  # `known`: what was a topic before this run
        repo_topics.persist(conn, projects, now)
    except Exception as e:
        log.warning("project topics: %s: %s", type(e).__name__, str(e)[:200])
    return load_active(conn, now)
