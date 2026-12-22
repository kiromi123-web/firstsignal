"""End-to-end run: fetch → store → cluster → score → (enrich) → filter → render → sinks."""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from . import emergent, llm, source_config, themes
from .cards import make_card
from .cluster import cluster
from .config import Config
from .eventstore import EventStore
from . import markets
from .lens import Lens
from .models import Card, Event, ScoreBreakdown
from .redact import redact
from .sinks import Sink, StdoutSink, build_sinks
from .sources import REGISTRY, Source, SourceSkipped
from .sources.github import snapshot_stars
from .topics import is_region_locked
from .storage import Store

log = logging.getLogger("firstsignal.pipeline")


def make_source(name: str, params: dict[str, Any], store: Store, env: dict[str, str] | None = None) -> Source:
    """`env`: credentials saved in the admin console, visible as environment variables during construction."""
    cls = REGISTRY[name]
    kwargs: dict[str, Any] = {}
    if "store" in inspect.signature(cls.__init__).parameters:
        kwargs["store"] = store
    with source_config.injected_env(env or {}):
        return cls(dict(params), **kwargs)


def _failure(e: Exception) -> str:
    # scrub before truncating: a secret cut in half at the limit would no longer be recognised
    return redact(f"{type(e).__name__}: {e}")[:200]


def fetch_all(config: Config, store: Store, since_dt: datetime,
              sources: list[Source] | None = None) -> tuple[dict[str, int], dict[str, str]]:
    """Fetch every enabled source (YAML + admin overrides); failures are recorded, never raised."""
    counts: dict[str, int] = {}
    skipped: dict[str, str] = {}
    if sources is None:
        sources = []
        overrides = source_config.SourceOverrides(store).all()
        for sc in source_config.effective_sources(config, overrides):
            if not sc.enabled:
                continue
            if sc.name not in REGISTRY:
                skipped[sc.name] = "unknown source"
                log.warning("source %s: unknown, skipped", sc.name)
                continue
            try:
                sources.append(make_source(sc.name, sc.params, store, source_config.stored_env(sc.name, overrides)))
            except SourceSkipped as e:
                skipped[sc.name] = redact(str(e)) or "skipped"
                log.warning("source %s: skipped (%s)", sc.name, skipped[sc.name])
            except Exception as e:  # bad params (now editable in the console) must not take the run down
                skipped[sc.name] = _failure(e)
                log.warning("source %s: could not be set up (%s)", sc.name, skipped[sc.name])
    for src in sources:
        try:
            items = src.fetch(since_dt)
        except SourceSkipped as e:
            skipped[src.name] = redact(str(e)) or "skipped"
            log.warning("source %s: skipped (%s)", src.name, skipped[src.name])
            continue
        except Exception as e:  # network errors, API changes: never crash the run
            skipped[src.name] = _failure(e)
            log.warning("source %s: failed (%s)", src.name, skipped[src.name])
            continue
        for it in items:
            it.metrics.setdefault("board", getattr(src, "board", "tech"))
        store.upsert_items(items)
        snapshot_stars(store, items)
        counts[src.name] = counts.get(src.name, 0) + len(items)
        log.info("source %s: %d items", src.name, len(items))
    return counts, skipped


def already_sent(store: Store, event_id: str, lens: str) -> bool:
    row = store.conn.execute("SELECT 1 FROM cards WHERE event_id=? AND lens=?", (event_id, lens)).fetchone()
    return row is not None


def score_events(events: list[Event], lens: Lens, store: Store,
                 now: datetime) -> tuple[list[tuple[Event, ScoreBreakdown]], int]:
    scored, dropped = [], 0
    for ev in events:
        bd = lens.score(ev, store=store, now=now)
        if bd is None:
            dropped += 1
        else:
            scored.append((ev, bd))
    scored.sort(key=lambda p: p[1].total, reverse=True)
    return scored, dropped


def run(config: Config, since: timedelta = timedelta(hours=48), dry_run: bool = False,
        sources: list[Source] | None = None, sinks: list[Sink] | None = None,
        store: Store | None = None, now: datetime | None = None,
        run_id: str | None = None) -> dict[str, Any]:
    """Run one pass. `sources`/`sinks`/`store` may be injected (tests).

    Non-dry runs also persist every scored event and a `runs` row (see eventstore)."""
    now = now or datetime.now(timezone.utc)
    since_dt = now - since
    own_store = store is None
    store = store or Store(config.db)
    lens = Lens.load(config.lens_path())
    es = None if dry_run else EventStore(store)
    if es is not None:
        run_id = es.start_run(run_id)
    try:
        stats = _run(config, lens, store, es, now, since_dt, dry_run, sources, sinks)
        if es is not None:
            stats["run_id"] = run_id
            es.finish_run(run_id, stats)
        return stats
    except Exception as e:
        if es is not None:
            es.finish_run(run_id, error=f"{type(e).__name__}: {e}"[:500])
        raise
    finally:
        if own_store:
            store.close()


# The LLM budget (FS_LLM_TRIAGE per run) is smaller than the number of eligible events, so the order
# decides what never gets judged. Bonus/malus on the rule score, from the share of judged events the
# model rated >= 61 in production 2026-12-14..17 (n judged): topics 42% (33), google_news 21% (38),
# x 15% (235), reddit_arctic 10% (513), producthunt 8% (61), cn_tech_news 5% (213), v2ex 5% (96),
# github 1% (78), hackernews 0.6% (177). It only reorders the queue — scores are untouched.
TRIAGE_PRIOR: dict[str, float] = {
    "topic": 10, "google_news": 8, "x": 6, "reddit_arctic": 4, "producthunt": 3,
    "github": -5, "hackernews": -5, "arxiv": -5, "devto": -3,
}
TRIAGE_OPEN_SHARE = 0.2  # slice of the budget spent in plain rule-score order, so a down-weighted source can still prove itself


def triage_order(pending: list[tuple[Event, ScoreBreakdown]], budget: int) -> list[tuple[Event, ScoreBreakdown]]:
    """Pick which not-yet-judged events get this run's LLM calls: mostly by rule score + source prior,
    with a reserved slice in plain rule-score order."""
    if budget <= 0 or not pending:
        return []

    def prior(ev: Event) -> float:
        return TRIAGE_PRIOR.get("topic" if ev.canonical_key.startswith("topic:") else ev.first_source, 0.0)

    ranked = sorted(pending, key=lambda eb: eb[1].total + prior(eb[0]), reverse=True)
    n_open = int(budget * TRIAGE_OPEN_SHARE) if budget >= 5 else 0
    picked = ranked[: budget - n_open]
    taken = {ev.id for ev, _ in picked}
    by_rule = sorted((eb for eb in pending if eb[0].id not in taken), key=lambda eb: eb[1].total, reverse=True)
    return picked + by_rule[:n_open]


# ───────────── leads that left the scan window keep being judged by the current standard ─────────────
# A run only judges what it clusters from the last 48h. A stored lead older than that kept the verdict it left
# with, for good: on 2026-12-18, 49 of the 70 tech leads at 50+ still carried a verdict from the previous model
# and prompt, which a reference model had shown to score about 9 points high.

_LATER_REASONS = ("LLM 研判", "待 LLM 研判", "中文圈", "中文网页", "全网中文网页", "国内需求热度")  # added to a breakdown after the rules ran
REJUDGE_DAYS = 30


def _stored_event(store: Store, row: Any, head: int = 5) -> tuple[Event, ScoreBreakdown, int]:
    """A stored lead as the judge needs it: the first `head` posts with their text (raw_items), and the rule
    part of its breakdown. Third value: how many posts the lead has."""
    from .models import RawItem
    stored = json.loads(row["items_json"])
    items = []
    for it in stored[:head]:
        raws = store.conn.execute("SELECT source, external_id, text FROM raw_items WHERE url=?", (it.get("url"),)).fetchall()
        raw = max((r for r in raws if r["source"] == it.get("source")), key=lambda r: len(r["text"] or ""), default=None) \
            or max(raws, key=lambda r: len(r["text"] or ""), default=None)
        when = it.get("published_at") or row["first_seen"]
        items.append(RawItem(source=it.get("source") or "", layer=it.get("layer") or "discussion",
                             external_id=raw["external_id"] if raw else it.get("url") or "", url=it.get("url") or "",
                             title=it.get("title") or "", text=(raw["text"] if raw else "") or "", author=it.get("author"),
                             published_at=datetime.fromisoformat(str(when).replace("Z", "+00:00")),
                             metrics=it.get("metrics") if isinstance(it.get("metrics"), dict) else {}))
    ev = Event(id=row["id"], canonical_key=row["canonical_key"], title=row["title"], items=items,
               first_seen=datetime.fromisoformat(row["first_seen"]), first_source=row["first_source"], board=row["board"] or "tech")
    key = row["canonical_key"][6:] if row["canonical_key"].startswith("topic:") else ""
    if themes.is_theme(key):  # the judge is told what the theme is (and a ban theme is 需求吐槽), as in a run
        ev.meta.update(themes.meta(key))
    bd = ScoreBreakdown.model_validate_json(row["breakdown_json"])
    reasons = [r for r in bd.reasons if not r.startswith(_LATER_REASONS)]
    rules = bd.model_copy(update={"reasons": reasons, "barrier_type": _rule_barrier(bd.hits, reasons, {it.get("source") for it in stored})})
    return ev, rules, len(stored)


def _rule_barrier(hits: dict[str, list[str]], reasons: list[str], sources: set[Any]) -> str:
    """The barrier type the rules gave a stored lead. The stored one may be the previous verdict's (blend()
    overwrites it), and the judge is to be told what the rules found, not what the last judge said.
    Same order as Lens.classify and the fallbacks in Lens.score, read back from the hits and reasons."""
    from .lens import BARRIER_GROUPS, BARRIER_PTS, REGION_LOCK_PTS
    scores = {g: len(hits.get(g, [])) * BARRIER_PTS[g] for g in BARRIER_GROUPS}
    # Reasons stored before the wording change say 中国大陆; both mark the same region lock.
    locked = any("不对国内直接提供服务" in r or "不对中国大陆直接提供服务" in r for r in reasons)
    if locked:
        scores["access_barrier"] += REGION_LOCK_PTS
    if "policy_watch" in sources:
        scores["policy_change"] += 8
    best = max(BARRIER_GROUPS, key=lambda g: scores[g])
    if scores[best] > 0:
        return BARRIER_GROUPS[best]
    clones = next((int(m.group(1)) for r in reasons if (m := re.match(r"复刻差：已冒出 (\d+) 个", r))), 0)
    return "复刻差" if clones >= 2 or any(r.startswith("复刻差：海外已有收入证据") for r in reasons) else "无"


def restore_risk_points(bd: ScoreBreakdown) -> None:
    """A lead stored before 2026-12-20 lost 4 rule points per risk word (lens.py, risk component): give them back,
    as the current lens scores it (risk words are a tag now). In place; the rule score moves with it."""
    from .lens import RISK_TAG
    full = 10.0
    lost = full - float(bd.components.get("risk", full))
    if lost <= 0:
        return
    bd.components["risk"] = full
    if "rule" in bd.components:
        bd.components["rule"] = round(min(100.0, bd.components["rule"] + lost), 1)
    bd.reasons = [f"{RISK_TAG}{r[len('风险：涉及 '):].rsplit('（', 1)[0]}（标签，不扣分）" if r.startswith("风险：涉及 ") else r
                  for r in bd.reasons]


def rule_score_of(bd: ScoreBreakdown) -> float:
    """The rule part of a stored tech lead's score. Stored since 2026-12-20 (components["rule"]); before that the
    total was (0.4 × rule + 0.6 × verdict) + saturation penalty, so it is worked back from that."""
    if "rule" in bd.components:
        return float(bd.components["rule"])
    if "llm" not in bd.components:
        return float(bd.total) - sum(bd.penalties.get(k, 0) for k in LATER_PENALTIES)
    pen = sum(bd.penalties.get(k, 0) for k in LATER_PENALTIES)
    return max(0.0, (bd.total - pen - 0.6 * bd.components["llm"]) / 0.4)


LATER_PENALTIES = ("zh_saturated", "unjudged")  # put on after the rules ran, not part of the rule score


def rejudge_outdated(store: Store, min_score: float, before: datetime, limit: int = 200,
                     now: datetime | None = None, days: int = REJUDGE_DAYS) -> dict[str, int]:
    """Judge again, by the current prompt, the stored tech leads at `min_score` or more whose verdict is from
    an older VERDICT_VERSION and that no run touches any more (updated_at < `before`).

    The score is rebuilt the way a run builds it: rule score (from the lead's last run in the window, kept) +
    the new verdict through llm.blend(), then the saturation penalty from the carried-over Chinese-diffusion check
    (dropped when the new verdict already says the Chinese supply is 很多). A failed call leaves the lead as it is,
    for the next run. `min_score=0, before=now, limit=huge` = rescore every judged tech lead of the last `days`."""
    now = now or datetime.now(timezone.utc)
    rows = store.conn.execute(
        "SELECT id, canonical_key, title, score, breakdown_json, first_seen, first_source, items_json, llm_json, board"
        " FROM events WHERE board='tech' AND lens='barrier_gap' AND merged_into IS NULL AND score>=? AND updated_at<? AND first_seen>=? AND llm_json IS NOT NULL"
        " ORDER BY score DESC", (min_score, before.isoformat(), (now - timedelta(days=days)).isoformat())).fetchall()
    todo = []
    for row in rows:
        old = json.loads(row["llm_json"]) or {}
        if old.get("_v") == llm.VERDICT_VERSION or old.get("opportunity_score") is None:
            continue
        try:  # a topic's judge samples across its sources (llm.sample_items): give it more than the first five
            todo.append((row, old, *_stored_event(store, row, head=40 if row["canonical_key"].startswith("topic:") else 5)))
        except Exception as e:  # one odd row must not stop the rest
            log.warning("rejudge %s: cannot rebuild (%s: %s)", row["id"], type(e).__name__, str(e)[:120])
        if len(todo) >= limit:
            break
    stats = {"due": len(todo), "done": 0, "failed": 0, "below": 0}
    def judge(t):  # the lead's own size, not the first `head` posts rebuilt for the judge
        stored = json.loads(t[0]["items_json"])
        return llm.enrich(t[2], t[3], posts=len(stored), sources=len({it.get("source") for it in stored}))
    for (row, old, ev, rules, n_items), new in zip(todo, llm.pmap(judge, todo)):
        if not new or new.get("opportunity_score") is None:
            stats["failed"] += 1
            continue
        if "zh_check" in old:
            new["zh_check"] = old["zh_check"]
        new |= {"_n_items": n_items, "_v": llm.VERDICT_VERSION, "_rejudged": now.isoformat(), "_score_before": row["score"]}
        bd = _apply_verdict(store, row, new)
        stats["done"] += 1
        stats["below"] += row["score"] >= min_score > bd.total
    return stats


def _apply_verdict(store: Store, row: Any, verdict: dict) -> ScoreBreakdown:
    """Rebuild a stored tech lead's score from its rule part and `verdict`, the way a run builds it, and save both."""
    bd = ScoreBreakdown.model_validate_json(row["breakdown_json"])
    restore_risk_points(bd)
    bd.total = rule_score_of(bd)  # blend() works from the rule score
    bd.penalties = {k: v for k, v in bd.penalties.items() if k not in LATER_PENALTIES}
    bd.reasons = [r for r in bd.reasons if not r.startswith(("LLM 研判", "待 LLM 研判"))]
    llm.blend(bd, verdict)
    _saturation(bd, verdict, row["canonical_key"])
    with store.conn:
        store.conn.execute("UPDATE events SET score=?, barrier_type=?, breakdown_json=?, llm_json=? WHERE id=?",
                           (bd.total, bd.barrier_type, bd.model_dump_json(), json.dumps(verdict, ensure_ascii=False), row["id"]))
    return bd


def reblend_stored(store: Store, now: datetime | None = None, days: int = REJUDGE_DAYS) -> dict[str, int]:
    """Recompute, without any model call, the score of every stored tech lead judged by the current prompt:
    llm.rubric_score() on the facts the verdict holds, then the same blend as a run. For changes to the rubric
    or the blend; a changed prompt needs rejudge_outdated()."""
    now = now or datetime.now(timezone.utc)
    rows = store.conn.execute(
        "SELECT id, canonical_key, score, breakdown_json, llm_json, items_json FROM events WHERE board='tech'"
        " AND lens='barrier_gap' AND first_seen>=? AND llm_json IS NOT NULL",
        ((now - timedelta(days=days)).isoformat(),)).fetchall()
    stats = {"seen": len(rows), "done": 0, "changed": 0}
    for row in rows:
        verdict = json.loads(row["llm_json"]) or {}
        if verdict.get("_v") != llm.VERDICT_VERSION or not isinstance(verdict.get("checks"), dict):
            continue
        if (money := llm.verified_revenue(json.loads(row["items_json"] or "[]"))):
            verdict["ctx"] = {**{k: v for k, v in (verdict.get("ctx") or {}).items() if k not in ("usd_30d", "fast")}, **money}
        rub = llm.rubric_score(verdict["checks"], verdict.get("ctx"), verdict)
        if rub is None:
            continue
        verdict["opportunity_score"], verdict["score_parts"] = rub
        bd = _apply_verdict(store, row, verdict)
        stats["done"] += 1
        stats["changed"] += bd.total != row["score"]
    return stats


def _saturation(bd: ScoreBreakdown, verdict: dict, canonical_key: str) -> None:
    """Re-apply the zh_saturated penalty from a stored check (rescoring), with the same rule as _zh_diffusion."""
    res = verdict.get("zh_check")
    if not isinstance(res, dict) or _supply_known(verdict):
        return
    topic = canonical_key[6:] if canonical_key.startswith("topic:") else None
    if topic and is_region_locked(topic, {}):
        return
    web = res.get("web") if isinstance(res.get("web"), dict) else None
    if (int(web.get("hits") or 0) >= WEB_SATURATED) if web is not None else res.get("total", 0) >= ZH_SATURATED:
        bd.penalties["zh_saturated"] = -10.0
        bd.total = round(max(0.0, bd.total - 10.0), 1)


def _supply_known(verdict: dict | None) -> bool:
    """The verdict already scored a crowded Chinese market (rubric cn_supply=很多): no second penalty for it.
    Before 2026-12-20 only the leads that happened to get a web check (8 per run) lost 10 points, so look-alike
    代充 posts sat 10+ points apart."""
    parts = (verdict or {}).get("score_parts") or {}
    return "cn_supply" in parts and parts["cn_supply"] < 0


UNJUDGED_CAP = 40.0  # a lead the judge has not read (failed call, over budget) can't outrank judged ones on rules alone


def cap_unjudged(bd: ScoreBreakdown) -> None:
    """Rule scores of big topics reach ~95 from post count alone; with a judge configured, an unjudged lead stays
    at UNJUDGED_CAP or below until it is judged (the next run retries it)."""
    if bd.total > UNJUDGED_CAP:
        bd.penalties["unjudged"] = round(UNJUDGED_CAP - bd.total, 1)
        bd.reasons.append(f"待 LLM 研判：规则分 {bd.total:.0f}，研判前最多按 {UNJUDGED_CAP:.0f} 分排")
        bd.total = UNJUDGED_CAP


def _still_fresh(cached: dict, n_items: int) -> bool:
    """Reuse a verdict until the event gained meaningful new evidence (topics grow every run)."""
    n0 = int(cached.get("_n_items") or 0)
    return n_items == n0 or (n0 > 0 and n0 <= n_items < max(n0 * 1.5, n0 + 5))


ZH_SATURATED = 20  # V2EX posts mentioning it → the Chinese info gap is gone
# 博查: Chinese web pages (top ~50, last 30 days) that name it. When this number exists it decides saturation:
# on 30 live leads (2026-12-18) V2EX counts of 141–816 came with 0 web pages (keyword collisions).
WEB_SATURATED = 10
ZH_REUSE_H = 24  # a re-judged lead (topics grow every run) keeps a check younger than this: no new paid call


def _recent_check(zh: dict | None, now: datetime) -> bool:
    try:
        return bool(zh) and now - datetime.fromisoformat(zh["checked_at"]) < timedelta(hours=ZH_REUSE_H)
    except (KeyError, TypeError, ValueError):
        return False


def _zh_diffusion(scored, extras: dict[str, dict], min_score: float, store: Store | None = None,
                  previous: dict[str, dict] | None = None, now: datetime | None = None) -> int:
    """Check Chinese diffusion for near-threshold LLM-judged events; cached inside the LLM verdict.
    `previous`: event id → the check stored with the verdict this run replaced (reused when < 24h old)."""
    from . import zh_check
    limit = int(os.environ.get("FS_ZH_CHECKS", "8"))
    now = now or datetime.now(timezone.utc)
    done = 0
    for ev, bd in scored:
        extra = extras.get(ev.id)
        if not extra or (bd.total < min_score - 10 and (extra.get("opportunity_score") or 0) < 50):
            continue
        if "zh_check" not in extra and _recent_check((previous or {}).get(ev.id), now):
            extra["zh_check"] = previous[ev.id]
        if "zh_check" not in extra:
            if done >= limit:
                continue
            terms = extra.get("zh_search_terms") or [ev.title[:40]]
            done += 1
            res = zh_check.check(terms, store=store, now=now)
            if res is None:
                continue  # transient failure: don't cache, retry next run
            extra["zh_check"] = res
        res = extra.get("zh_check")
        web = res.get("web") if isinstance(res, dict) and isinstance(res.get("web"), dict) else None
        topic = ev.canonical_key[6:] if ev.canonical_key.startswith("topic:") else None
        if res and topic and is_region_locked(topic, ev.meta):
            # For region-locked products Chinese chatter = demand heat, not a closed info gap.
            bd.reasons.append(f"国内需求热度：V2EX「{res['term']}」{res.get('total', 0)} 帖"
                              + (f"、全网中文网页近 30 天 {web['hits']} 篇" if web else "") + "（锁区产品，讨论越多需求越大，不扣分）")
        elif web is not None:
            hits, term = int(web.get("hits") or 0), web.get("term")
            if hits >= WEB_SATURATED and _supply_known(extra):
                bd.reasons.append(f"中文网页近 30 天已有 {hits} 篇提到「{term}」（博查），研判已按国内同类很多计分，不重复扣分")
            elif hits >= WEB_SATURATED:
                pen = -10.0
                bd.penalties["zh_saturated"] = pen
                bd.total = round(bd.total + pen, 1)
                bd.reasons.append(f"中文网页近 30 天已有 {hits} 篇提到「{term}」（博查），信息差打折（{pen:.0f}）")
            elif hits == 0:
                collide = res.get("total", 0) >= ZH_SATURATED
                bd.reasons.append(f"全网中文网页近 30 天 0 篇提到「{term}」（博查），信息差仍在"
                                  + (f"；V2EX「{res['term']}」{res['total']} 帖是同词误撞，不扣分" if collide else ""))
            else:
                bd.reasons.append(f"全网中文网页近 30 天 {hits} 篇提到「{term}」（博查），开始扩散")
        elif res and res.get("total", 0) >= ZH_SATURATED and _supply_known(extra):
            bd.reasons.append(f"中文圈已有 {res['total']} 帖（V2EX「{res['term']}」），研判已按国内同类很多计分，不重复扣分")
        elif res and res.get("total", 0) >= ZH_SATURATED:
            pen = -10.0
            bd.penalties["zh_saturated"] = pen
            bd.total = round(bd.total + pen, 1)
            bd.reasons.append(f"中文圈已有 {res['total']} 帖（V2EX「{res['term']}」），信息差打折（{pen:.0f}）")
        elif res and res.get("total") == 0:
            bd.reasons.append(f"中文圈 0 帖（V2EX「{res['term']}」），信息差仍在")
    return done


def _run(config: Config, lens: Lens, store: Store, es: EventStore | None, now: datetime,
         since_dt: datetime, dry_run: bool, sources: list[Source] | None,
         sinks: list[Sink] | None) -> dict[str, Any]:
    counts, skipped = fetch_all(config, store, since_dt, sources)
    all_items = store.items(since=since_dt)
    try:
        emergent_topics = emergent.refresh(store, now)
    except Exception as e:  # detection must never break the run
        log.warning("emergent topics: %s", e)
        emergent_topics = {}
    from .cluster import THEME_DAYS, theme_backlog
    tech = [i for i in all_items if markets.board_of(i) == "tech"]
    older = [i for i in store.items(since=now - timedelta(days=THEME_DAYS))
             if markets.board_of(i) == "tech" and i.published_at < since_dt]
    # Posts that name a topic but are about somebody else's product keep their own identity (subjects.py).
    assign: dict[str, str | None] = {}
    subject_stats: dict[str, Any] = {}
    if es is not None:
        try:
            from .subjects import Subjects, topic_posts
            subj = Subjects(store.conn)
            posts = topic_posts(tech + theme_backlog(tech, older, emergent_topics), emergent_topics)
            if config.llm and not dry_run:
                subject_stats = subj.judge(posts, now, emergent_topics)
            assign = subj.assign({it.url: t for it, t in posts}, emergent_topics)
            subject_stats["moved"] = len(assign)
        except Exception as e:  # never break the run over this
            log.warning("topic subjects: %s", e)
    tech += theme_backlog(tech, older, emergent_topics, assign)
    from .cluster import item_key
    from .stories import Stories, story_backlog
    story_links = Stories(store.conn).links() if es is not None else {}
    tech += story_backlog({item_key(i) for i in tech}, [i for i in older if i.url not in {t.url for t in tech}],
                          story_links, item_key)
    events = cluster(tech, emergent=emergent_topics, story=story_links, assign=assign,
                     context=[i for i in all_items if markets.board_of(i) in ("tech", "cn")])
    # Prediction-market questions are supporting evidence on this board: they stay only inside an event
    # that other sources also report (a topic), never as an event of their own.
    events = [ev for ev in events if any(it.source != "polymarket" for it in ev.items)]
    scored, dropped = score_events(events, lens, store, now)

    # LLM triage: rules pre-filter, the model judges the top candidates and its score is blended in.
    use_llm = config.llm and llm.configured()
    extras: dict[str, dict] = {}
    llm_calls = llm_cached = llm_failed = zh_checked = titles_zh = 0
    if use_llm:
        top_n = int(os.environ.get("FS_LLM_TRIAGE", "20"))
        floor = float(os.environ.get("FS_LLM_FLOOR", "25"))
        outdated, pending = [], []
        prev_zh: dict[str, dict] = {}
        for ev, bd in scored:
            # Reuse a verdict unless the event picked up new evidence (more items) since it was judged.
            cached = es.get_llm(ev.id) if es is not None else None
            if cached and isinstance(cached.get("zh_check"), dict):
                prev_zh[ev.id] = cached["zh_check"]
            if cached and _still_fresh(cached, len(ev.items)):
                extras[ev.id] = cached  # an older prompt version still scores fine; upgrade with spare budget
                llm_cached += 1
                if cached.get("_v") != llm.VERDICT_VERSION:
                    outdated.append((ev, bd))
            elif bd.total >= floor:
                pending.append((ev, bd))
        # New events first, then verdicts from an older prompt with whatever budget is left.
        batch = triage_order(pending, top_n)
        outdated.sort(key=lambda eb: -(extras[eb[0].id].get("opportunity_score") or 0))
        batch += outdated[: max(0, top_n - len(batch))]
        llm_calls = len(batch)
        # The model calls run in parallel (FS_LLM_CONCURRENCY); only this thread touches the store.
        for (ev, _), extra in zip(batch, llm.pmap(lambda eb: llm.enrich(eb[0], eb[1]), batch)):
            if extra:
                extra["_n_items"] = len(ev.items)
                extra["_v"] = llm.VERDICT_VERSION
                extras[ev.id] = extra
            else:
                llm_failed += 1
        for ev, bd in scored:
            if ev.id in extras:
                llm.blend(bd, extras[ev.id])
            else:
                cap_unjudged(bd)
        zh_checked = _zh_diffusion(scored, extras, config.thresholds.min_score, store, prev_zh, now)
        scored.sort(key=lambda eb: eb[1].total, reverse=True)

    merged, story_stats = 0, {}
    if es is not None:
        es.save_events(scored, lens.name, now)  # all scored events, for the web UI
        # posts that ran as events of their own before their topic/theme formed: the topic card holds them now
        merged = es.mark_merged([ev for ev, _ in scored], "tech", since=now - timedelta(days=THEME_DAYS + 1))
        if not dry_run:
            for eid, extra in extras.items():
                es.set_llm(eid, extra)
            # events retelling one story (stories.py): new candidate pairs judged, confirmed ones merged
            if os.environ.get("FS_STORY_MERGE", "1") != "0":
                try:
                    story_stats = Stories(store.conn).run(now, judge=use_llm)
                except Exception as e:  # never break the run
                    log.warning("story merge: %s: %s", type(e).__name__, e)
    above = [(e, b) for e, b in scored if b.total >= config.thresholds.min_score]
    fresh = above if dry_run else [(e, b) for e, b in above if not already_sent(store, e.id, lens.name)]
    picked = fresh[: config.thresholds.max_cards]

    out_sinks = [StdoutSink()] if dry_run else (sinks if sinks is not None else build_sinks(config.sinks))
    cards: list[tuple[Event, Card]] = []
    for ev, bd in picked:
        extra = extras.get(ev.id)
        card = make_card(ev, bd, lens=lens.name, llm=extra, now=now)
        cards.append((ev, card))
        for sink in out_sinks:
            try:
                sink.send(card, ev.title)
            except Exception as e:
                log.warning("sink %s: failed (%s)", sink.name, e)
        if not dry_run:
            store.save_card(card)
            if es is not None and extra:
                es.set_llm(ev.id, extra)
    board_stats, m_scored, m_extras = markets.run_boards(
        [i for i in all_items if markets.board_of(i) != "tech"], store, es, now, config, dry_run, out_sinks,
        bool(use_llm))
    if es is not None and not dry_run and use_llm:
        todo = es.missing_zh_titles(int(os.environ.get("FS_LLM_TITLE_MAX", "120")))
        translated = llm.translate_titles(todo)
        es.set_zh_titles(translated)
        titles_zh = len(translated)
    custom_n = 0
    if es is not None and not dry_run:
        from . import custom_boards
        try:
            custom_n = custom_boards.run_due(store, es, limit=int(os.environ.get("FS_CUSTOM_PER_RUN", "5")))
        except Exception as e:  # custom boards must never break the main run
            log.warning("custom boards: %s", e)
    launch_stats: dict[str, int] = {}
    if es is not None and not dry_run:
        from . import launch
        try:  # briefs for new leads + the 3/7/30-day look-back; neither may break the run
            cand = config.thresholds.candidate_score
            if use_llm:  # before the briefs: a brief copies the verdict's 「下一步」
                launch_stats["rejudged"] = rejudge_outdated(store, cand - 10, before=now, now=now,
                                                            limit=int(os.environ.get("FS_REJUDGE_PER_RUN", "200")))["done"]
            from . import lookup
            launch_stats["trends"] = lookup.run_due_trends(store, es, cand, now=now)  # before briefs: they cite it
            if use_llm:
                launch_stats["briefs"] = launch.write_due_briefs(store, es, cand, int(os.environ.get("FS_BRIEFS_PER_RUN", "30")))
            launch_stats["reviews"] = launch.run_due_reviews(store, es, cand, now=now,
                                                             limit=int(os.environ.get("FS_REVIEWS_PER_RUN", "8")))
        except Exception as e:
            log.warning("launch jobs: %s: %s", type(e).__name__, str(e)[:200])
    digest_n = 0
    if not dry_run:
        from . import digest
        digest_n = digest.maybe_send(scored + m_scored, {**extras, **m_extras}, store, out_sinks,
                                     config.thresholds.candidate_score, config.thresholds.min_score, now, dry_run)
    return {
        "boards": board_stats,
        "custom_boards_run": custom_n,
        "launch": launch_stats,
        "candidates": sum(1 for _, b in scored
                          if config.thresholds.candidate_score <= b.total < config.thresholds.min_score),
        "digest_sent": digest_n,
        "items": counts,
        "events": len(events),
        "merged_into_topics": merged,
        "story_merge": story_stats,
        "topic_subjects": subject_stats,
        "emergent_topics": sorted(emergent_topics),
        "scored": len(scored),
        "dropped_risk": dropped,
        "llm_triaged": len(extras),
        "llm_calls": llm_calls,
        "llm_cached": llm_cached,
        "llm_failed": llm_failed,
        "zh_checked": zh_checked,
        "titles_zh": titles_zh,
        "above_min": len(above),
        "already_sent": len(above) - len(fresh),
        "emitted": len(cards),
        "skipped_sources": skipped,
        "sinks": [s.name for s in out_sinks],
        "top": [{"score": c.score, "title": e.title, "barrier_type": c.breakdown.barrier_type}
                for e, c in cards],
        "best_scored": [{"score": b.total, "title": e.title, "barrier_type": b.barrier_type}
                        for e, b in scored[:3]],
    }
