"""Project topics: the name of a repo that takes off late ("Orca") becomes a topic when posts corroborate it.

The burst detector (emergent.py) wants a name to jump inside 48h against a 14-day baseline. A project that
burns slowly never does: stablyai/orca had 13 posts in 6 sources over a week (2026-12-15..21), recent share /
baseline share 3.1 against BURST_RATIO 5.0, so its posts stayed single-post events at 10-15 points. Loosening
the burst rule would promote more of what it already promotes by mistake ("legacy", "street", "sale").

So the looser rule only applies to a name somebody else vouches for: a repo the GitHub sources flagged as hot
(sources/github.py, metrics.hot). Over WINDOW_DAYS its name must
  * pass the name guard (topic_key): one to three plain words, not an acronym, not made of common words, not a
    vendor / model family ("claude-code-best-practice", "gemini-skills", "GNM", "ds4" fail here),
  * not read as an ordinary word where capitalisation tells (English titles, mid-sentence: "plugins", "skills"),
  * be named in >= MIN_POSTS posts from >= MIN_SOURCES sources that are about this repo (about()),
  * with >= MIN_STRONG of them tied to the repo by more than the name: a link to the repo or its homepage, or
    words from its description / GitHub topics ("Orca … 让Claude和Codex同台组队写代码").

A promoted topic is stored like a burst topic (emergent_topics) with the repo in its stats, so cluster.py can
put the repo's own item into the card, and so about() keeps other things of the same name out: another repo
called Orca, "Orca Slicer", a post linking to orca.so, an English headline none of whose words fit the project.
What the rules cannot tell ("Orca 手续费又涨了", the Solana DEX) is left to the post classifier (subjects.py,
`unrelated`), which is told what the repo is.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .emergent import (COMMON, PROPER_MIN, SKIP_BOARDS, VENDOR_ALIASES, EmergentTopic, _CJK, _proper_vote,
                       clean_title)
from .normalize import canonical_key

# Numbers chosen on the production copy of 2026-12-21, with every repo of that day's trending pages and star
# pool (342 names) treated as hot: the name guard stops 79; 6 names pass everything (orca 13 posts / 6
# sources / 4 strong, freefall 11/5/11, unsloth 6/2/6, magpie 6/3/4, immich 4/2/2, tailremote 4/4/2), each a
# project its posts are really about. What the other tests stop: the ordinary-word test "skills" (14 posts,
# 7 sources, capitalised in 0 of 18 English uses), "analytics" (1/11), "happy" (1/9), "editor" (1/24),
# "weekly" (2/29), "plugins" (0/6); MIN_STRONG "electron" (9 posts, 5 sources, none tied to the repo).
# Of the 19 repos that really were hot that day, two pass: orca and immich.
WINDOW_DAYS = 7  # the wave a slow burner is counted over (cluster.THEME_DAYS: the card holds the same days)
MIN_POSTS = 4
MIN_SOURCES = 2
MIN_STRONG = 2
FOREIGN_MIN = 3  # a title with this many informative words, none of them the project's: another thing of that name
ORDINARY_VOTES = 3  # English mid-sentence uses needed before a name is called an ordinary word
AHEAD = timedelta(days=1)  # feeds that stamp local time as UTC date posts hours ahead; a run's item list has no upper bound either

_PROJECT_SOURCES = {"github", "producthunt", "huggingface", "appstore", "policy_watch"}
_FAMILY_WORDS = {"gpt", "chatgpt", "sora", "codex", "claude", "gemini", "veo", "grok", "deepseek", "kling"}
# description words that say nothing about which project it is (on top of emergent.COMMON, minus the vendors:
# for a project the ecosystems it names are its context)
_CONTEXT_STOP = (COMMON - set(VENDOR_ALIASES) - _FAMILY_WORDS) | {
    "run", "runs", "running", "written", "based", "powered", "support", "supports", "supported", "official",
    "modern", "lightweight", "single", "everyday", "designed", "provides", "includes", "allows", "awesome",
    "user", "users", "www", "http", "https", "github", "com", "html", "docs"}
_SHARED_HOSTS = {"github.com", "github.io", "x.com", "twitter.com", "npmjs.com", "pypi.org", "youtube.com",
                 "youtu.be", "discord.gg", "discord.com", "t.me", "reddit.com", "medium.com", "notion.site",
                 "vercel.app", "netlify.app", "pages.dev", "huggingface.co", "readthedocs.io", "gitbook.io"}
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
_HOST = re.compile(r"https?://([^/\s?#]+)", re.I)


@dataclass
class Repo:
    full_name: str  # "stablyai/orca", as GitHub writes it
    desc: str = ""
    topics: list[str] = field(default_factory=list)
    homepage: str = ""

    @property
    def name(self) -> str:
        return self.full_name.split("/", 1)[-1]

    @property
    def owner(self) -> str:
        return self.full_name.split("/", 1)[0]


def _host(url: str | None) -> str:
    m = _HOST.match(url or "")
    return m.group(1).lower().removeprefix("www.") if m else ""


def repo_key(full_name: str) -> str:
    """normalize.canonical_key of the repo's page: what every item about the repo itself is keyed by."""
    return f"gh:{full_name.lower()}"


def topic_key(repo_name: str) -> tuple[str | None, str]:
    """(topic key, '') for a repo name that can be a topic, else (None, why not)."""
    from .topics import family_spans
    name = (repo_name or "").strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*", name):
        return None, "不是纯字母数字的名字（含 . _ 或以数字开头）"
    words = name.lower().split("-")
    if len(words) > 3:
        return None, "超过三个词，是一句描述不是名字"
    if any(len(w) < 3 for w in words) or (len(words) == 1 and len(name) < 4):
        return None, "太短，重名太多"
    if name.isupper() and len(name) <= 5:
        return None, "缩写"
    if any(w in VENDOR_ALIASES or w in _FAMILY_WORDS for w in words) or family_spans(" ".join(words)):
        return None, "含厂商/已有模型家族名，归那边的话题"
    if all(w in COMMON for w in words):
        return None, "全是常用词"
    return "-".join(words), ""


def vocab(repo: Repo) -> set[str]:
    """The project's own words: its description, GitHub topics and owner, minus what any project says."""
    text = " ".join([repo.desc or "", " ".join(repo.topics or ()).replace("-", " "), repo.owner.replace("-", " ")])
    own = set(repo.name.lower().split("-")) | {repo.name.lower().replace("-", "")}
    return {w for w in (m.lower() for m in _LATIN.findall(text)) if w not in _CONTEXT_STOP and w not in own}


def _vocab_of(topic: EmergentTopic) -> set[str]:
    return set(topic.stats.get("vocab") or ())


def _ties(words: set[str]) -> set[str]:
    """The words strong enough to tie a post to the project: four letters and up, or a vendor / model name.
    "bot" (a GitHub topic of stablyai/orca) also sits in "Solana Sniper Bot … Covers Pump.fun, PumpSwap, Orca"."""
    return {w for w in words if len(w) >= 4 or w in _FAMILY_WORDS or w in VENDOR_ALIASES}


def _homepage_host(homepage: str | None) -> str:
    host = _host(homepage if "://" in (homepage or "") else f"https://{homepage}" if homepage else "")
    return "" if not host or any(host == s or host.endswith("." + s) for s in _SHARED_HOSTS) else host


def _links(url: str | None, linked: str | None) -> list[str]:
    return [u for u in (url, linked) if u]


def _informative(title: str, own: set[str]) -> list[str]:
    """Name-like or content words of a title that could say what it is about (no common words, vendors, acronyms)."""
    out = []
    for m in _LATIN.finditer(clean_title(title)):
        w = m.group(0)
        lw = w.lower()
        if lw in COMMON or lw in VENDOR_ALIASES or lw in own or (w.isupper() and len(w) <= 5):
            continue
        out.append(lw)
    return out


def _longer_name(text: str, topic: EmergentTopic, known: set[str]) -> bool:
    """Every mention is part of a longer name ("Orca Slicer", "Orca DEX", "the Solana Orca pools").
    A Title Case Headline reads the same ("Orca Beats Conductor"): it is left out too, as its own event —
    a post missing from the card costs less than another product's post inside it."""
    hits = list(topic.pattern.finditer(text))
    if not hits:
        return False

    def foreign(word: str) -> bool:
        lw = word.lower()
        return (len(word) >= 3 and word[0].isupper() and lw not in COMMON and lw not in VENDOR_ALIASES
                and lw not in known)
    for m in hits:
        after = re.match(r"[ \-]([A-Za-z][A-Za-z0-9]+)", text[m.end():])
        before = re.search(r"([A-Za-z][A-Za-z0-9]+)[ \-]$", text[:m.start()])
        mid_sentence = bool(before) and bool(text[:before.start()].strip(" \"'“”‘’([-–—:"))
        if not ((after and foreign(after.group(1))) or (before and mid_sentence and foreign(before.group(1)))):
            return False
    return True


def evidence(title: str, text: str | None, url: str | None, linked: str | None,
             topic: EmergentTopic) -> str | None:
    """How a post that names a project topic relates to the repo behind it.

    "link" / "context": tied to the repo by more than the name (strong); "name": names it and nothing says
    otherwise; None: another thing of the same name."""
    repo = topic.stats.get("repo")
    if not repo:
        return "name"
    mine = repo_key(repo)
    home = _homepage_host(topic.stats.get("homepage"))
    own = set(topic.key.split("-")) | {topic.key.replace("-", "")}
    for link in _links(url, linked):
        key = canonical_key(link)
        if key == mine or (home and _host(link) == home):
            return "link"
    for link in _links(url, linked):
        key = canonical_key(link)
        if key.startswith("gh:") and key != mine and own & set(re.split(r"[/\-_.]", key[3:])):
            return None  # somebody else's repo of that name
        host = _host(link)
        if home and host and host != home and own & set(host.split(".")[:-1]) \
                and not any(host == s or host.endswith("." + s) for s in _SHARED_HOSTS):
            return None  # another site carrying the name (orca.so when the project lives at orca.dev)
    words = _vocab_of(topic)
    clean = clean_title(title)
    if _longer_name(clean, topic, words):
        return None
    body = re.sub(r"<[^>]+>", " ", text or "")[:600]
    seen = {w.lower() for w in _LATIN.findall(clean + " " + body)}
    if seen & _ties(words):
        return "context"
    if len(set(_informative(title, own)) - words) >= FOREIGN_MIN:
        return None
    return "name"


def about(item: Any, topic: EmergentTopic) -> bool:
    """Is this post (a RawItem naming the topic) about the topic's repo, and not something else of that name?"""
    linked = (item.metrics or {}).get("linked_url") if getattr(item, "metrics", None) else None
    return evidence(item.title, item.text, item.url, linked, topic) is not None


def own_item_topic(key: str, emergent: Mapping[str, EmergentTopic] | None) -> str | None:
    """Topic whose repo an event key is (gh:stablyai/orca → "orca"): the repo's own item belongs in its card."""
    if not emergent or not key.startswith("gh:"):
        return None
    return next((k for k, t in emergent.items() if t.stats.get("repo") and repo_key(t.stats["repo"]) == key), None)


def own_ecosystem(found: set[str], emergent: Mapping[str, EmergentTopic]) -> set[str]:
    """Drop the model families a project names in its own description from the topics a title names:
    "用 Claude Code 的朋友，如果装了 Orca 看额度…" is about Orca, the tool that runs Claude Code."""
    mine = {k for k in found if k in emergent and emergent[k].stats.get("repo")}
    if not mine or len(found) == 1:
        return found
    words = set().union(*(_vocab_of(emergent[k]) for k in mine))
    return {k for k in found if k in mine or k in emergent or k.split("-", 1)[0] not in words}


# detection -----------------------------------------------------------------------------------------

def hot_repos(conn: sqlite3.Connection, now: datetime, days: int = WINDOW_DAYS) -> list[Repo]:
    """Repos the GitHub sources flagged as hot in the last `days` (newest item per repo)."""
    since = (now - timedelta(days=days)).astimezone(timezone.utc).isoformat()
    out: dict[str, Repo] = {}
    for ext, metrics in conn.execute(
            "SELECT external_id, metrics FROM raw_items WHERE source='github' AND external_id LIKE '%#hot-%'"
            " AND published_at >= ? ORDER BY published_at", (since,)):
        m = json.loads(metrics or "{}")
        full = ext.split("#", 1)[0]
        out[full.lower()] = Repo(full_name=full, desc=m.get("description") or "",
                                 topics=[str(t) for t in m.get("topics") or []], homepage=m.get("homepage") or "")
    return list(out.values())


def _posts(conn: sqlite3.Connection, since: datetime, until: datetime) -> list[tuple]:
    rows = conn.execute(
        """SELECT source, external_id, title, text, published_at, json_extract(metrics, '$.board'), url,
                  json_extract(metrics, '$.linked_url')
           FROM raw_items WHERE published_at >= ? AND published_at < ?""",
        (since.astimezone(timezone.utc).isoformat(), until.astimezone(timezone.utc).isoformat())).fetchall()
    out, seen = [], set()
    for r in rows:
        source, _, title, _, _, board, _, _ = r
        low = (title or "").lower()
        if board in SKIP_BOARDS or source in _PROJECT_SOURCES or low.startswith(("show hn", "launch hn")):
            continue  # projects keep their own events; a repo naming another repo proves nothing
        norm = re.sub(r"\W+", " ", low).strip()
        if not norm or norm in seen:  # cross-posted duplicates count once
            continue
        seen.add(norm)
        out.append(r)
    return out


def ordinary(topic: EmergentTopic, posts: list[tuple]) -> tuple[bool, int, int]:
    """(reads as an ordinary word, capitalised uses, informative uses) from English titles, where a name is
    capitalised mid-sentence and a word is not ("an order of magnitude", "agent skills")."""
    votes = []
    for _, _, title, *_ in posts:
        if _CJK.search(title or ""):
            continue
        text = clean_title(title)
        for m in topic.pattern.finditer(text):
            v = _proper_vote(text, m.start(), m.end(), m.group(0))
            if v is not None:
                votes.append(v)
    up = sum(votes)
    return (len(votes) >= ORDINARY_VOTES and up / len(votes) < PROPER_MIN), up, len(votes)


def assess(repo: Repo, posts: list[tuple]) -> dict[str, Any]:
    """Everything the rule looks at for one hot repo: the report of why it was or was not promoted."""
    key, why = topic_key(repo.name)
    out: dict[str, Any] = {"repo": repo.full_name, "key": key, "promoted": False, "why": why, "posts": 0,
                           "sources": [], "strong": 0, "members": [], "rejected": []}
    if key is None:
        return out
    words = sorted(vocab(repo))
    topic = EmergentTopic(key=key, name=repo.name, stats={
        "repo": repo.full_name, "homepage": repo.homepage, "desc": (repo.desc or "")[:300], "vocab": words,
        "rule": "repo"})
    first_word = key.split("-")[0]
    named = [r for r in posts if first_word in (r[2] or "").lower() and topic.pattern.search(clean_title(r[2]))]
    is_word, up, n = ordinary(topic, named)
    out["capitalised"] = f"{up}/{n}"
    surfaces: Counter = Counter()
    first = None
    sources, strong, zh = set(), 0, set()
    for source, ext, title, text, published, _, url, linked in named:
        ev = evidence(title, text, url, linked, topic)
        if ev is None:
            out["rejected"].append((source, ext, title))
            continue
        out["members"].append((source, ext, title, ev))
        sources.add(source)
        strong += ev != "name"
        for m in topic.pattern.finditer(clean_title(title)):
            surfaces[m.group(0)] += 1
        ts = datetime.fromisoformat(published)
        ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        first = ts if first is None or ts < first else first
        if _CJK.search(title or ""):
            zh.add(source)
    out.update(posts=len(out["members"]), sources=sorted(sources), strong=strong)
    if is_word:
        out["why"] = f"英文标题里多数是小写的普通词（大写 {up}/{n}）"
    elif len(out["members"]) < MIN_POSTS or len(sources) < MIN_SOURCES:
        out["why"] = f"提到它的帖子不够（{len(out['members'])} 条 / {len(sources)} 个信源，要 {MIN_POSTS} / {MIN_SOURCES}）"
    elif strong < MIN_STRONG:
        out["why"] = f"只有 {strong} 条帖子能对上这个仓库（链接或简介里的词），要 {MIN_STRONG}"
    else:
        name = max(surfaces, key=lambda s: (surfaces[s], s[0].isupper(), s)) if surfaces else repo.name
        topic.name = name
        topic.first_seen = first
        topic.stats.update(items=len(out["members"]), sources=sorted(sources), zh_sources=sorted(zh), strong=strong)
        out.update(promoted=True, why="", topic=topic)
    return out


def corroborate(conn: sqlite3.Connection, now: datetime,
                known: Mapping[str, EmergentTopic] | None = None) -> tuple[dict[str, EmergentTopic], list[dict]]:
    """Project topics the hot repos of the last WINDOW_DAYS earn now, and the assessment of every hot repo.

    `known`: the topics active before this run. A name that was a topic already — a burst topic ("Rattle",
    Anthropic's), or another repo's project topic — is left exactly as it is: the burst card keeps collecting
    its posts by name alone, and the repo keeps its own event."""
    repos = hot_repos(conn, now)
    if not repos:
        return {}, []
    posts = _posts(conn, now - timedelta(days=WINDOW_DAYS), now + AHEAD)
    found: dict[str, EmergentTopic] = {}
    report = []
    for repo in sorted(repos, key=lambda r: r.full_name.lower()):
        a = assess(repo, posts)
        prev = (known or {}).get(a["key"]) if a["key"] else None
        if a["promoted"] and prev is not None and (prev.repo or "").lower() != repo.full_name.lower():
            a.update(promoted=False, why=f"{a['key']} 已经是话题（{prev.repo or '突发话题'}），不改它")
        if a["promoted"] and a["key"] in found:
            a.update(promoted=False, why=f"和 {found[a['key']].stats['repo']} 重名，先到先得")
        if a["promoted"]:
            found[a["key"]] = a["topic"]
        report.append(a)
    return found, report


def persist(conn: sqlite3.Connection, found: Mapping[str, EmergentTopic], now: datetime) -> None:
    """Store project topics next to the burst topics (same table; `stats` carries the repo). Running it again
    with the same topics only moves last_seen and refreshes the counts.

    A row that exists is this repo's own topic from an earlier run, or the same name bursting in this very run
    (corroborate() refused every other topic that was there before). The burst row keeps its name and gains
    the repo — unless the burst rule put a vendor on it ("OpenAI Skydive"): that is the vendor's product."""
    ts = now.astimezone(timezone.utc).isoformat()
    with conn:
        for k, t in found.items():
            row = conn.execute("SELECT vendor, stats_json FROM emergent_topics WHERE key=?", (k,)).fetchone()
            if row is not None:
                old = json.loads(row[1] or "{}")
                if row[0] and not old.get("repo"):
                    continue
                conn.execute("UPDATE emergent_topics SET last_seen=?, stats_json=? WHERE key=?",
                             (ts, json.dumps({**old, **t.stats}, ensure_ascii=False), k))
            else:
                conn.execute(
                    "INSERT INTO emergent_topics (key, name, vendor, region_locked, first_seen, last_seen, stats_json)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (k, t.name, None, 0, (t.first_seen or now).astimezone(timezone.utc).isoformat(), ts,
                     json.dumps(t.stats, ensure_ascii=False)))
