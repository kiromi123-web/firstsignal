"""Who a topic post is about: the topic itself, or somebody else's product that merely names it.

A title naming one known model puts a post in that model's topic card (topics.py). "Cheapest/Fastest Uncensored
DeepSeek v4.1 1214 Flash – 812 token/s" (a third-party site selling inference, 466 points on HN) landed in the
DeepSeek V4.1 card next to two 1-point ARC-AGI posts, was judged as 「大厂发布，国内本来就能用」 and scored 7.5.
Burst-detected topics have the same problem from the other side: "sale" grouped every 「For Sale - $X : <a
side project>」 listing, "street" every Techmeme headline quoting the Wall Street Journal.

So each post a topic would take in is classified once (cached in topic_subjects):
  topic        about the topic itself: its launch, official posts retold, news, benchmarks, reviews, use, gripes;
  resale       a shop selling the vendor's accounts / top-ups / relay access (成品号、代充、中转);
  third_party  somebody else's product / service / site / tool that uses, wraps or hosts it;
  unrelated    not about it at all (the name is a common word, a person, something else of that name).
third_party and unrelated posts (confidence >= SPLIT_MIN) keep their own identity in cluster() like a Show HN
post, become events of their own and are judged as leads of their own. resale posts move to the vendor's 代充
theme card ("Claude 0 封号 成品号" was sitting in the ban card), except under a specific model, where a 代充 post
is the demand evidence of its launch (cluster.item_topic). When in doubt the judge keeps the post in the topic.
Resale themes themselves are left alone: selling access is what those cards are about.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from . import repo_topics, themes
from .models import RawItem

log = logging.getLogger("firstsignal.subjects")

SPLIT_MIN = 80
MAX_CALLS = int(os.environ.get("FS_SUBJECT_CALLS", "80"))  # new posts classified per run (the rest wait)
SPLIT_DAYS = 7
CONTEXT_TITLES = 6  # other titles of the card shown to the judge: what an emergent name ("Rattle") stands for
SUBJECTS = ("topic", "resale", "third_party", "unrelated")

SCHEMA = """
CREATE TABLE IF NOT EXISTS topic_subjects (
    url TEXT NOT NULL, topic TEXT NOT NULL, subject TEXT NOT NULL, confidence INTEGER, product TEXT, reason TEXT,
    model TEXT, created_at TEXT NOT NULL, PRIMARY KEY (url, topic)
);
"""

# The vendor's own sites: a post linking there is the vendor speaking (or retold), never a third party.
OFFICIAL = {
    "OpenAI": ("openai.com", "chatgpt.com", "sora.com"),
    "Anthropic": ("anthropic.com", "claude.ai", "claude.com"),
    "Google": ("google", "blog.google", "deepmind.google", "deepmind.com", "gemini.google.com", "ai.google.dev"),
    "xAI": ("x.ai", "grok.com"),
    "DeepSeek": ("deepseek.com",),
    "快手": ("kuaishou.com", "klingai.com", "kling.kuaishou.com"),
}

SYSTEM = ("You decide what a post in a tech lead feed is about. Answer only with JSON. Always reason in Simplified "
          "Chinese. 拿不准时判 topic（留在话题里）。")
PROMPT = """一个话题卡在汇总关于「{name}」{vendor}的讨论。判断下面这条帖子的主体是什么。

这张话题卡里的其他帖子（帮你弄清「{name}」指的是什么）：
{context}

- topic：在讲「{name}」本身：{what}
- resale：在卖{owner}的账号或访问渠道：成品号、会员代充/代购、拼车合租、API 中转，主打价格、质保、不封号、免梯子。
- third_party：主体是别人（不是{owner}）的产品、服务、网站、工具或项目，帖子在发布、推销或展示这个东西，「{name}」只是被它用到、接入、包装或托管。例：第三方平台卖更便宜/更快的「{name}」推理或 API；某个 App、插件、客户端、套壳站接入了「{name}」；有人发自己用「{name}」做的项目。
- unrelated：帖子讲的是另一个同名的东西（普通英文单词、人名、别的产品或协议），或「{name}」只是顺口一提、帖子在讲完全不相干的事。

边界：评测/跑分机构公布「{name}」的成绩 → topic；找「{name}」的 bug、分析它的实现、批评它 → topic；新闻报道「{name}」本身的发布、降价、宕机、封禁 → topic；教别人怎么用「{name}」→ topic；第三方平台宣布上线「{name}」并主打自己的价格、速度、无审查 → third_party；新闻里的主角是某家公司接入「{name}」做出的产品 → third_party。

【帖子】
来源：{source}
标题：{title}
链接：{link}
正文：{text}

只输出 JSON：{{"subject": "topic / resale / third_party / unrelated", "product": "resale / third_party 时写那个店铺/产品/网站名，否则空", "confidence": 0-100, "reason": "一句中文理由"}}"""

_TOPIC_WHAT = ("它的发布或更新、官方消息及其转述、新闻报道、跑分评测、使用体验、教程、价格或额度变化、和其他模型的比较、"
               "对它的吐槽或讨论")
_BAN_WHAT = "这家公司的账号封禁/风控潮：被封的经历、申诉、吐槽、新闻、怎么避免被封的讨论"


def _host(url: str | None) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1).lower().removeprefix("www.") if m else ""


def link_of(it: RawItem | dict) -> str:
    """The page a post points at (HN / X / Reddit link out), else the post itself."""
    metrics = (it.metrics if isinstance(it, RawItem) else it.get("metrics")) or {}
    url = it.url if isinstance(it, RawItem) else it.get("url")
    return metrics.get("linked_url") or url or ""


def is_official(link: str, vendor: str | None) -> bool:
    host = _host(link)
    return bool(vendor) and any(host == d or host.endswith("." + d) or host.split(".")[0] == d
                                for d in OFFICIAL.get(vendor, ()))


def topic_meta(topic: str, emergent: dict | None = None) -> tuple[str, str | None, bool]:
    """(display name, vendor, is a ban theme)."""
    from .topics import VENDOR, display
    if themes.is_theme(topic):
        m = themes.meta(topic)
        return m["name"], m.get("vendor"), topic.endswith("-ban")
    em = (emergent or {}).get(topic)
    if em is not None:
        return em.name, em.vendor, False
    return display(topic), VENDOR.get(topic.split("-", 1)[0]), False


def specific(topic: str, emergent: dict | None = None) -> bool:
    """A specific model or product (gpt-6.3-astra, an emergent topic), as cluster.item_topic tells them apart."""
    return not themes.is_theme(topic) and ("-" in topic or (emergent or {}).get(topic) is not None)


def resale_theme(topic: str, emergent: dict | None = None) -> str | None:
    """Where a 代充 post found under `topic` belongs: the vendor's resale theme; None under a specific model (the
    post stays there, as cluster.item_topic keeps it) or when the vendor has no theme."""
    if specific(topic, emergent):
        return None
    vendor = topic_meta(topic, emergent)[1]
    for v, (_, _, name, _) in themes.VENDORS.items():
        if name == vendor:
            return f"{v}-resale"
    return None


def skip(topic: str) -> bool:
    """Resale themes: every post there sells something, and that is what the card is about."""
    return themes.is_theme(topic) and topic.endswith("-resale")


def classify(it: RawItem, topic: str, emergent: dict | None = None,
             call: Callable[..., str] | None = None, context: list[str] | None = None) -> dict[str, Any] | None:
    """The judge's answer for one post, or None on failure (asked again next run)."""
    from . import llm
    name, vendor, ban = topic_meta(topic, emergent)
    who, owner = (f"（{vendor}）" if vendor else ""), vendor or f"「{name}」的出品方"
    em = (emergent or {}).get(topic)
    if em is not None and em.repo:  # a project topic: say which project, or another thing called Orca reads as this one
        who = f"（GitHub 开源项目 {em.repo}：{(em.stats.get('desc') or '')[:200]}）"
        owner = f"{em.repo} 的作者"
    prompt = PROMPT.format(name=name, vendor=who, owner=owner,
                           what=_BAN_WHAT if ban else _TOPIC_WHAT, source=it.source,
                           context="\n".join(f"- {t[:120]}" for t in (context or [])) or "（无）", title=it.title[:300],
                           link=link_of(it)[:200], text=re.sub(r"\s+", " ", it.text or "")[:700] or "（无）")
    try:
        raw = (call or llm._call)(prompt, system=SYSTEM, max_tokens=300)
    except Exception as e:
        log.warning("subject %s: %s", it.url, str(e)[:120])
        return None
    m = re.search(r"\{.*\}", raw or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else None
    except ValueError:
        from .markets import loads_lenient
        data = loads_lenient(raw)
    if not isinstance(data, dict) or str(data.get("subject")) not in SUBJECTS:
        return None
    try:
        conf = int(float(data.get("confidence") or 0))
    except (TypeError, ValueError):
        conf = 0
    return {"subject": data["subject"], "confidence": conf, "product": str(data.get("product") or "")[:80],
            "reason": str(data.get("reason") or "")[:300]}


class Subjects:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript(SCHEMA)

    def decided(self) -> dict[tuple[str, str], tuple[str, int]]:
        return {(u, t): (s, c or 0) for u, t, s, c in
                self.conn.execute("SELECT url, topic, subject, confidence FROM topic_subjects")}

    def assign(self, topic_of: dict[str, str], emergent: dict | None = None) -> dict[str, str | None]:
        """url → where a post goes instead of the topic it names (`topic_of`: url → that topic): None = an event
        of its own, else a resale theme. Only answers given for that topic (or its family) count."""
        out: dict[str, str | None] = {}
        for (u, t), (s, c) in self.decided().items():
            if s == "topic" or c < SPLIT_MIN or u not in topic_of or not related(topic_of[u], t):
                continue
            if s == "resale":
                if specific(topic_of[u], emergent):
                    continue  # a 代充 post under a specific model stays there: the demand evidence of its launch
                out[u] = resale_theme(topic_of[u], emergent)
            else:
                out[u] = None
        return out

    def judge(self, posts: Iterable[tuple[RawItem, str]], now: datetime, emergent: dict | None = None,
              call: Callable[..., str] | None = None, max_calls: int = MAX_CALLS) -> dict[str, int]:
        """Classify the (post, topic) pairs not decided yet: posts linking to the vendor's own site are the
        topic without asking; the rest go to the judge, highest-engagement first, each shown a few other titles
        of its topic (from this batch and the stored card)."""
        from . import llm
        posts = list(posts)
        done = self.decided()
        done_urls: dict[str, list[tuple[str, str]]] = {}
        for u, t in done:
            done_urls.setdefault(u, []).append((u, t))
        stats = {"asked": 0, "failed": 0, "official": 0, "split": 0}
        todo, seen = [], set()
        stamp = now.isoformat()
        with self.conn:
            for it, topic in posts:
                if skip(topic) or (it.url, topic) in seen or any(u == it.url and related(t, topic) for u, t in done_urls.get(it.url, ())):
                    continue
                seen.add((it.url, topic))
                if is_official(link_of(it), topic_meta(topic, emergent)[1]):
                    self.conn.execute("INSERT OR REPLACE INTO topic_subjects VALUES (?,?,?,?,?,?,?,?)",
                                      (it.url, topic, "topic", 100, "", "链接是厂商自己的网站", "rule", stamp))
                    stats["official"] += 1
                    continue
                em = (emergent or {}).get(topic)
                if em is not None and em.repo and repo_topics.evidence(
                        it.title, it.text, it.url, (it.metrics or {}).get("linked_url"), em) == "link":
                    # the repo's own item, or a post linking to the repo / its homepage: the project speaking
                    self.conn.execute("INSERT OR REPLACE INTO topic_subjects VALUES (?,?,?,?,?,?,?,?)",
                                      (it.url, topic, "topic", 100, "", "链接是这个项目自己的仓库或主页", "rule", stamp))
                    stats["official"] += 1
                    continue
                todo.append((it, topic))
        if not todo or not (call or llm.configured()):
            return stats
        todo.sort(key=lambda p: -engagement(p[0]))
        todo = todo[:max_calls]
        titles: dict[str, list[str]] = {}
        for it, topic in sorted(posts, key=lambda p: -engagement(p[0])):
            titles.setdefault(topic, []).append(it.title)
        for topic in {t for _, t in todo}:
            row = self.conn.execute("SELECT items_json FROM events WHERE canonical_key=? AND board='tech'",
                                    (f"topic:{topic}",)).fetchone()
            if row:
                stored = sorted(json.loads(row[0]), key=lambda i: -engagement(i))
                titles[topic] = titles.get(topic, []) + [i.get("title") or "" for i in stored]

        def context(it: RawItem, topic: str) -> list[str]:
            out = []
            for t in titles.get(topic, []):
                if t != it.title and t not in out:
                    out.append(t)
            return out[:CONTEXT_TITLES]
        answers = llm.pmap(lambda p: classify(p[0], p[1], emergent, call, context(p[0], p[1])), todo)
        with self.conn:
            for (it, topic), ans in zip(todo, answers):
                if ans is None:
                    stats["failed"] += 1
                    continue
                stats["asked"] += 1
                stats["split"] += ans["subject"] != "topic" and ans["confidence"] >= SPLIT_MIN
                self.conn.execute("INSERT OR REPLACE INTO topic_subjects VALUES (?,?,?,?,?,?,?,?)",
                                  (it.url, topic, ans["subject"], ans["confidence"], ans["product"], ans["reason"],
                                   os.environ.get("FS_LLM_MODEL", ""), stamp))
        return stats


def related(a: str, b: str) -> bool:
    """Same topic, or one is the other's family ("gpt" / "gpt-6.3-astra": a run may fold one into the other)."""
    return a == b or a.startswith(b + "-") or b.startswith(a + "-")


def engagement(it: RawItem | dict) -> float:
    m = (it.metrics if isinstance(it, RawItem) else it.get("metrics")) or {}
    return sum(float(m.get(k) or 0) for k in ("points", "score", "num_comments", "comments", "likes", "retweets",
                                               "favorite_count", "views") if isinstance(m.get(k), (int, float)))


def topic_posts(items: list[RawItem], emergent: dict | None = None) -> list[tuple[RawItem, str]]:
    """(post, topic it would join) for every post cluster() would tag with a topic."""
    from .cluster import _group_topic, item_key
    out = []
    groups: dict[str, list[RawItem]] = {}
    for it in items:
        groups.setdefault(item_key(it), []).append(it)
    for key, its in groups.items():
        if (t := _group_topic(key, its, emergent)):
            out += [(it, t) for it in its]
    return out


# ───────────── backfill: split stored topic cards ─────────────

def _raw(store, it: dict, first_seen: str) -> RawItem:
    raws = store.conn.execute("SELECT * FROM raw_items WHERE url=?", (it.get("url"),)).fetchall()
    r = max((r for r in raws if r["source"] == it.get("source")), key=lambda r: len(r["text"] or ""), default=None)
    when = datetime.fromisoformat(str(it.get("published_at") or first_seen).replace("Z", "+00:00"))
    if r is not None:
        return RawItem(source=r["source"], layer=r["layer"], external_id=r["external_id"], url=r["url"], title=r["title"],
                       text=r["text"] or "", author=r["author"], published_at=when,
                       fetched_at=datetime.fromisoformat(r["fetched_at"].replace("Z", "+00:00")),
                       metrics=it.get("metrics") if isinstance(it.get("metrics"), dict) else json.loads(r["metrics"] or "{}"))
    return RawItem(source=it.get("source") or "", layer=it.get("layer") or "discussion", external_id=it.get("url") or "",
                   url=it.get("url") or "", title=it.get("title") or "", author=it.get("author"), published_at=when,
                   metrics=it.get("metrics") if isinstance(it.get("metrics"), dict) else {})


def stored_cards(store, now: datetime, days: int = SPLIT_DAYS) -> list[tuple[Any, str, list[dict], list[RawItem]]]:
    """(row, topic, stored items, posts) of the visible tech topic cards updated in the last `days` (not resale)."""
    rows = store.conn.execute(
        "SELECT * FROM events WHERE board='tech' AND canonical_key LIKE 'topic:%' AND merged_into IS NULL AND updated_at>=?",
        ((now - timedelta(days=days)).isoformat(),)).fetchall()
    cards = []
    for row in rows:
        topic = row["canonical_key"][6:]
        if skip(topic):
            continue
        items = json.loads(row["items_json"])
        cards.append((row, topic, items, [_raw(store, it, row["first_seen"]) for it in items]))
    return cards


def known_emergent(store) -> dict:
    """Every burst topic ever detected (a stored card may be older than the active ones)."""
    from . import emergent
    return emergent.load_active(store.conn, datetime(2000, 1, 1, tzinfo=timezone.utc))


def classify_stored(store, now: datetime, days: int = SPLIT_DAYS, call: Callable[..., str] | None = None,
                    max_calls: int = 5000) -> dict[str, Any]:
    cards = stored_cards(store, now, days)
    st = Subjects(store.conn).judge([(r, t) for _, t, _, raws in cards for r in raws], now, known_emergent(store),
                                    call=call, max_calls=max_calls)
    return {"classify": st, "cards": len(cards), "posts": sum(len(c[3]) for c in cards)}


def split_stored(store, es, lens, now: datetime | None = None, days: int = SPLIT_DAYS, judge: bool = True,
                 call: Callable[..., str] | None = None, max_calls: int = 5000,
                 min_score: float = 60.0) -> dict[str, Any]:
    """Take the posts that are not about their topic out of the stored tech topic cards of the last `days`.

    Each such post (grouped by its own key, as a run groups it) becomes an event of its own, scored by the lens
    and judged like a new event in a run; the topic card keeps the rest, gets its title count back and is judged
    again. A card left with one post or none is hidden (merged_into = the first event its posts went to), as a
    run would no longer build it. Nothing is deleted."""
    from . import llm
    from .cluster import build_event, item_key
    from .pipeline import _apply_verdict, _stored_event, _zh_diffusion, cap_unjudged, score_events
    now = now or datetime.now(timezone.utc)
    s = Subjects(store.conn)
    cards = stored_cards(store, now, days)
    em = known_emergent(store)
    st = s.judge([(r, t) for _, t, _, raws in cards for r in raws], now, em, call=call, max_calls=max_calls) if judge \
        else {"asked": 0}
    out = {"classify": st, "cards": 0, "posts": 0, "moved": 0, "events": 0, "hidden_cards": 0, "rejudged_cards": 0,
           "judged": 0, "split": [], "moves": []}
    new_events, changed = [], []
    theme_rows = {row["canonical_key"][6:]: row for row, *_ in cards}
    for row in store.conn.execute("SELECT * FROM events WHERE board='tech' AND canonical_key LIKE 'topic:%-resale'"
                                  " AND merged_into IS NULL"):
        theme_rows[row["canonical_key"][6:]] = row
    moved: dict[str, list[dict]] = {}  # resale theme → stored items moving in
    for row, topic, items, raws in cards:
        to = s.assign({r.url: topic for r in raws}, em)
        moving = {u for u, t in to.items() if t is not None and t in theme_rows}
        gone = set(to) - moving
        if not to:
            continue
        out["cards"] += 1
        out["posts"] += len(gone)
        out["moved"] += len(moving)
        for it in items:
            if it.get("url") in moving:
                moved.setdefault(to[it["url"]], []).append(it)
                out["moves"].append((it.get("url"), row["id"], theme_rows[to[it["url"]]]["id"]))
        keep = [it for it in items if it.get("url") not in to]
        groups: dict[str, list[RawItem]] = {}
        for r in raws:
            if r.url in gone:
                groups.setdefault(item_key(r), []).append(r)
        if len(keep) <= 1:  # a run would not build a topic card from one post: it is an event of its own too
            for r in raws:
                if r.url not in gone:
                    groups.setdefault(item_key(r), []).append(r)
        evs = [build_event(k, g) for k, g in groups.items()]
        for ev in evs:
            out["split"].append((ev.id, row["id"], [r.url for r in ev.items]))
        new_events += evs
        changed.append((row, keep, evs, next((theme_rows[to[u]]["id"] for u in moving), None)))
    scored, _ = score_events(new_events, lens, store, now)
    use_llm = judge and (call is not None or llm.configured())
    if use_llm and scored:
        verdicts = llm.pmap(lambda eb: llm.enrich(eb[0], eb[1]), scored)
    else:
        verdicts = [None] * len(scored)
    extras = {}
    for (ev, bd), v in zip(scored, verdicts):
        if v:
            v.update(_n_items=len(ev.items), _v=llm.VERDICT_VERSION)
            llm.blend(bd, v)
            extras[ev.id] = v
            out["judged"] += 1
        elif use_llm:
            cap_unjudged(bd)
    if use_llm and extras:
        out["zh_checked"] = _zh_diffusion(scored, extras, min_score, store, {}, now)
    es.save_events(scored, lens.name, now)
    for (ev, _), v in zip(scored, verdicts):
        if v:
            es.set_llm(ev.id, v)
    out["events"] = len(scored)
    # the topic cards: fewer posts, judged again on what they hold now
    rejudge = []
    with store.conn:
        for row, keep, evs, theme_id in changed:
            if len(keep) <= 1:  # hidden under the first event its posts went to (a resale card if all moved there)
                into = evs[0].id if evs else theme_id
                store.conn.execute("UPDATE events SET merged_into=? WHERE id=?", (into, row["id"]))
                out["hidden_cards"] += 1
                continue
            title = re.sub(r"（\d+ 条讨论）$", f"（{len(keep)} 条讨论）", row["title"])
            store.conn.execute("UPDATE events SET items_json=?, title=? WHERE id=?",
                               (json.dumps(keep, ensure_ascii=False), title, row["id"]))
            rejudge.append(row["id"])
        for theme, its in moved.items():
            row = store.conn.execute("SELECT * FROM events WHERE id=?", (theme_rows[theme]["id"],)).fetchone()
            have = json.loads(row["items_json"])
            urls = {i.get("url") for i in have}
            have += [i for i in its if i.get("url") not in urls]
            have.sort(key=lambda i: str(i.get("published_at") or ""))
            title = re.sub(r"（\d+ 条讨论）$", f"（{len(have)} 条讨论）", row["title"])
            store.conn.execute("UPDATE events SET items_json=?, title=? WHERE id=?",
                               (json.dumps(have, ensure_ascii=False), title, row["id"]))
            rejudge.append(row["id"])
    rows = [store.conn.execute("SELECT * FROM events WHERE id=?", (i,)).fetchone() for i in rejudge]
    if use_llm and rows:
        todo = [(r, *_stored_event(store, r, head=40)) for r in rows]
        res = llm.pmap(lambda t: llm.enrich(t[1], t[2], posts=t[3], sources=len({i.source for i in t[1].items})), todo)
        for (r, ev, _, n), v in zip(todo, res):
            if not v or v.get("opportunity_score") is None:
                continue
            old = json.loads(r["llm_json"] or "{}")
            if "zh_check" in old:
                v["zh_check"] = old["zh_check"]
            v |= {"_n_items": n, "_v": llm.VERDICT_VERSION, "_rejudged": now.isoformat(), "_score_before": r["score"]}
            _apply_verdict(store, r, v)
            out["rejudged_cards"] += 1
    if use_llm:
        out["late_judged"] = judge_split_events(store, now, days, {e.id for e, _ in scored} | set(rejudge))
    return out


def judge_split_events(store, now: datetime, days: int = SPLIT_DAYS, skip_ids: set[str] = frozenset()) -> int:
    """Judge the events made only of posts taken out of a topic that carry no verdict by the current prompt.

    A run splits the posts of its own window itself (cluster(assign=...)) but judges ~20 new events per run; the
    rest wait capped at UNJUDGED_CAP, and the stored cards they left are no longer anyone's to split."""
    from . import llm
    from .pipeline import _apply_verdict, _stored_event
    # resale posts are not split: they move into a resale card (or stay under a specific model)
    out_urls = {u for (u, _), (sj, cf) in Subjects(store.conn).decided().items()
                if sj in ("third_party", "unrelated") and cf >= SPLIT_MIN}
    todo = []
    for row in store.conn.execute(
            "SELECT * FROM events WHERE board='tech' AND canonical_key NOT LIKE 'topic:%' AND merged_into IS NULL"
            " AND updated_at>=?", ((now - timedelta(days=days)).isoformat(),)):
        urls = {i.get("url") for i in json.loads(row["items_json"])}
        verdict = json.loads(row["llm_json"] or "null") or {}
        if row["id"] in skip_ids or not urls or not urls <= out_urls or verdict.get("_v") == llm.VERDICT_VERSION:
            continue
        todo.append(row)
    if not todo:
        return 0
    prepared = [(r, *_stored_event(store, r, head=40)) for r in todo]
    res = llm.pmap(lambda t: llm.enrich(t[1], t[2], posts=t[3], sources=len({i.source for i in t[1].items})), prepared)
    done = 0
    for (r, _, _, n), v in zip(prepared, res):
        if v and v.get("opportunity_score") is not None:
            v |= {"_n_items": n, "_v": llm.VERDICT_VERSION}
            _apply_verdict(store, r, v)
            done += 1
    return done
