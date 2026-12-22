"""Group RawItems into Events."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from .models import LAYER_RANK, Event, RawItem
from .normalize import canonical_key, jaccard, title_tokens
from collections import Counter

from . import repo_topics, themes
from .topics import VENDOR, _less_specific, display, topic_context, topic_of_item

JACCARD_THRESHOLD = 0.6


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def item_key(item: RawItem) -> str:
    linked = item.metrics.get("linked_url") if item.metrics else None
    return canonical_key(item.url, linked) or f"{item.source}:{item.external_id}"


def _order(item: RawItem) -> tuple:
    return (_aware(item.published_at), LAYER_RANK.get(item.layer, 99), item.source)


def event_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def build_event(key: str, items: list[RawItem]) -> Event:
    items = sorted(items, key=_order)
    first = items[0]
    layer_first: dict[str, datetime] = {}
    for it in items:
        ts = _aware(it.published_at)
        if it.layer not in layer_first or ts < layer_first[it.layer]:
            layer_first[it.layer] = ts
    return Event(
        id=event_id(key),
        canonical_key=key,
        title=first.title,
        items=items,
        first_seen=_aware(first.published_at),
        first_source=first.source,
        layer_first_seen=layer_first,
    )


def cluster(items: list[RawItem], threshold: float = JACCARD_THRESHOLD, topics: bool = True,
            emergent: dict | None = None, context: list[RawItem] | None = None,
            story: dict[str, str] | None = None, assign: dict[str, str | None] | None = None) -> list[Event]:
    """Group by canonical key, then merge groups whose titles overlap (Jaccard >= threshold).

    `assign`: posts that name a topic but are about something else (subjects.py), url → None (a third-party
    product: no topic, its own identity, like a Show HN post) or the theme it belongs to instead (a 代充 shop
    found in a ban card goes to the vendor's resale card).

    `emergent`: burst-detected product topics (see emergent.refresh) merged like the known families. A
    project topic among them (repo_topics.py: a hot repo's name) also takes in the repo's own item, the one
    project that does not keep its own identity: the card is about that project.
    `context`: wider item set (all boards) used to measure a topic's spread; defaults to `items`."""
    groups: dict[str, list[RawItem]] = {}
    for it in items:
        groups.setdefault(item_key(it), []).append(it)

    keys = list(groups)
    tokens = {k: set().union(*(title_tokens(i.title) for i in groups[k])) for k in keys}
    parent = {k: k for k in keys}

    def find(k: str) -> str:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    # Topic tags first: a topic component must never absorb a project (repo / Show HN / Product Hunt)
    # through title similarity — "Open Source Skydive" (a repo) ≈ "Open source Skydive" (a post) would
    # otherwise hand the whole Skydive topic a gh: key and the topic event would disappear.
    assign = assign or {}
    moved = {k: next((assign[it.url] for it in groups[k] if it.url in assign), "") for k in keys}
    is_own = {k: moved[k] is None for k in keys}
    topic_of_key = {}
    for k in keys:
        if topics and not is_own[k] and (t := _group_topic(k, groups[k], emergent)):
            topic_of_key[k] = moved[k] or t
    alias = _collapse_prefixes(Counter(t for k, t in topic_of_key.items() for _ in groups[k] if not themes.is_theme(t)))
    topic_of_key = {k: alias.get(t, t) for k, t in topic_of_key.items()}
    comp_topics = {k: {topic_of_key[k]} if k in topic_of_key else set() for k in keys}
    # the repo behind a project topic is that topic's subject, not a project passing by
    own_repo = {k for k in keys if topics and repo_topics.own_item_topic(k, emergent)}
    comp_project = {k: is_own[k] or (k not in own_repo and _is_project_group(k, groups[k])) for k in keys}

    def union(a: str, b: str) -> bool:
        ra, rb = find(a), find(b)
        if ra == rb:
            return False
        tp = comp_topics[ra] | comp_topics[rb]
        if len(tp) > 1 or (tp and (comp_project[ra] or comp_project[rb])):
            return False
        parent[rb] = ra
        comp_topics[ra] = tp
        comp_project[ra] = comp_project[ra] or comp_project[rb]
        return True

    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if find(a) != find(b) and jaccard(tokens[a], tokens[b]) >= threshold:
                union(a, b)

    # Topic merge: groups whose title names the same frontier model/product become one topic event.
    by_topic: dict[str, str] = {}
    for k, t in topic_of_key.items():
        if t in by_topic:
            union(by_topic[t], k)
        else:
            by_topic[t] = k

    # Story merge (stories.py): events the judge confirmed retell one story; never into or across a topic card.
    story = story or {}
    for k in keys:
        a = story.get(k)
        if a in groups and not comp_topics[find(k)] and not comp_topics[find(a)] and find(k) != find(a):
            parent[find(k)] = find(a)
            comp_project[find(a)] = comp_project[find(a)] or comp_project[find(k)]
    anchors = set(story.values())

    merged: dict[str, list[str]] = {}
    for k in keys:
        merged.setdefault(find(k), []).append(k)

    events: list[Event] = []
    ctx = topic_context(context if context is not None else items, emergent) if topic_of_key else {}
    # A project topic's card spans THEME_DAYS (theme_backlog), `context` only the scan window: its spread is
    # measured over the posts the card holds as well, or the V2EX thread that started it would not count.
    waves = {t for t in set(topic_of_key.values()) if (emergent or {}).get(t) is not None and emergent[t].repo}
    if waves and context is not None:
        seen = {(i.source, i.external_id) for i in context}
        late = topic_context([i for k, t in topic_of_key.items() if t in waves for i in groups[k]
                              if (i.source, i.external_id) not in seen], emergent)
        for t in waves & late.keys():
            c = ctx.setdefault(t, {"sources": [], "zh_sources": [], "alts": [], "mentions": 0})
            ctx[t] = {"sources": sorted(set(c["sources"]) | set(late[t]["sources"])),
                      "zh_sources": sorted(set(c["zh_sources"]) | set(late[t]["zh_sources"])),
                      "alts": sorted(set(c["alts"]) | set(late[t]["alts"])),
                      "mentions": c["mentions"] + late[t]["mentions"]}
    for members in merged.values():
        all_items = [it for k in members for it in groups[k]]
        # Prefer a structured key (gh:/hf:) as the canonical one for the merged event.
        key = sorted(members, key=lambda k: (k not in anchors, 0 if k[:3] in ("gh:", "hf:") else 1, -len(groups[k]), k))[0]
        topics = {topic_of_key[k] for k in members if k in topic_of_key}
        # a repo keeps its gh: key, except the one a project topic is about once posts have joined it
        if len(topics) == 1 and (key[:3] not in ("gh:", "hf:") or key in own_repo) and len(members) >= 2:
            t = topics.pop()
            ev = build_event(f"topic:{t}", all_items)
            em = (emergent or {}).get(t)
            if themes.is_theme(t):
                ev.meta.update(themes.meta(t))
            elif em is not None:
                ev.meta.update(name=em.name, vendor=em.vendor, region_locked=em.region_locked, emergent=True)
                if em.repo:
                    ev.meta["repo"] = em.repo
            ev.meta.update(ctx.get(t, {}))
            ev.title = f"话题：{display(t, ev.meta)}（{len(all_items)} 条讨论）"
            ev.entities = [t]
            events.append(ev)
            continue
        events.append(build_event(key, all_items))
    events.sort(key=lambda e: e.first_seen)
    return events


THEME_DAYS = 7  # a theme card holds the whole wave, not just the scan window


def theme_backlog(fresh: list[RawItem], older: list[RawItem], emergent: dict | None = None,
                  assign: dict[str, str | None] | None = None) -> list[RawItem]:
    """Posts from before the scan window that belong to a theme still active in it.

    A ban wave runs for days; the scan window is 48h. Without these the theme card would shrink every hour
    while the single-post events it absorbed stay hidden, and the wave's first days would vanish.
    A project topic (repo_topics.py) is a wave of the same kind: its name was counted over these THEME_DAYS,
    spread too thin for any 48h, so its card holds them too — with the repo's own item."""
    projects = {k: t for k, t in (emergent or {}).items() if t.repo}

    def theme(it: RawItem) -> str | None:
        if projects and (own := repo_topics.own_item_topic(item_key(it), projects)):
            return own
        if assign and it.url in assign:  # subjects.py moved it: its own event, or another theme
            t = assign[it.url]
            return t if t and themes.is_theme(t) and not _is_project_group(item_key(it), [it]) else None
        named = any(t.pattern.search(it.title or "") for t in projects.values())
        if not (named or themes.may_have_theme(it.title, it.text)) or _is_project_group(item_key(it), [it]):
            return None
        t = item_topic(it, emergent)
        return t if t and (themes.is_theme(t) or t in projects) else None
    active = {t for it in fresh if (t := theme(it))}
    seen = {it.url for it in fresh}
    return [it for it in older if it.url not in seen and theme(it) in active] if active else []


def _is_project_group(key: str, items: list[RawItem]) -> bool:
    """Repos, Show HN, Product Hunt launches (and policy pages): they keep their own identity."""
    if key[:3] in ("gh:", "hf:"):
        return True
    first = sorted(items, key=_order)[0]
    if first.source in ("producthunt", "github", "huggingface", "appstore", "policy_watch", "trustmrr"):
        return True
    return first.title.lower().startswith(("show hn", "launch hn"))


def _group_topic(key: str, items: list[RawItem], emergent: dict | None = None) -> str | None:
    """Topic for a canonical group; products (repos, Show HN, Product Hunt) keep their own identity —
    except the repo a project topic is about (and posts linking straight to it), which is that topic."""
    if (own := repo_topics.own_item_topic(key, emergent)):
        return own
    if _is_project_group(key, items):
        return None
    return item_topic(sorted(items, key=_order)[0], emergent)


def item_topic(item: RawItem, emergent: dict | None = None) -> str | None:
    """Model/product topic or vendor theme (themes.py) of one post.

    A ban post is about the vendor's accounts, whatever model it names ("Claude Code 又封号了" → claude-ban);
    a 代充/中转 post naming a specific model stays with that model ("GPT 6.3 Astra 代充" → gpt-6.3-astra), as
    the demand evidence of its launch. A theme of another vendor than the named product = two stories → None."""
    topic = topic_of_item(item, emergent)
    theme, in_title = themes.theme_of_item(item.title, item.text, item.source, item.metrics)
    if not theme:
        return topic
    if topic is None:
        return theme
    if not in_title:
        return topic
    em = (emergent or {}).get(topic)
    specific = "-" in topic or em is not None
    t_vendor = themes.meta(theme)["vendor"]
    p_vendor = em.vendor if em is not None else VENDOR.get(topic.split("-", 1)[0])
    if theme.endswith("-ban"):
        return theme if t_vendor == p_vendor or not specific else None
    return topic if specific else theme


def _collapse_prefixes(topics: Counter) -> dict[str, str]:
    """gpt-6.3 → gpt-6.3-astra when that is the only more specific variant seen in this batch;
    gpt-astra (no version) → gpt-6.3-astra when that version holds ≥75% of the versioned Astra mentions."""
    alias = {}
    for t in topics:
        if any(ch.isdigit() for ch in t):
            longer = [o for o in topics if o != t and o.startswith(t + "-")]
            if len(longer) == 1:
                alias[t] = longer[0]
        elif "-" in t:
            versioned = [o for o in topics if _less_specific(t, o) and any(ch.isdigit() for ch in o)]
            if versioned:
                top = max(versioned, key=lambda o: topics[o])
                if topics[top] >= 0.75 * sum(topics[o] for o in versioned):
                    alias[t] = top
    return alias
