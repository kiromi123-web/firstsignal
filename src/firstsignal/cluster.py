"""Group RawItems into Events."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from .models import LAYER_RANK, Event, RawItem
from .normalize import canonical_key, jaccard, title_tokens
from collections import Counter

from .topics import _less_specific, display, topic_context, topic_of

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
            emergent: dict | None = None, context: list[RawItem] | None = None) -> list[Event]:
    """Group by canonical key, then merge groups whose titles overlap (Jaccard >= threshold).

    `emergent`: burst-detected product topics (see emergent.refresh) merged like the known families.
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
    topic_of_key = {k: t for k in keys if topics and (t := _group_topic(k, groups[k], emergent))}
    alias = _collapse_prefixes(Counter(t for k, t in topic_of_key.items() for _ in groups[k]))
    topic_of_key = {k: alias.get(t, t) for k, t in topic_of_key.items()}
    comp_topics = {k: {topic_of_key[k]} if k in topic_of_key else set() for k in keys}
    comp_project = {k: _is_project_group(k, groups[k]) for k in keys}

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

    merged: dict[str, list[str]] = {}
    for k in keys:
        merged.setdefault(find(k), []).append(k)

    events: list[Event] = []
    ctx = topic_context(context if context is not None else items, emergent) if topic_of_key else {}
    for members in merged.values():
        all_items = [it for k in members for it in groups[k]]
        # Prefer a structured key (gh:/hf:) as the canonical one for the merged event.
        key = sorted(members, key=lambda k: (0 if k[:3] in ("gh:", "hf:") else 1, -len(groups[k]), k))[0]
        topics = {topic_of_key[k] for k in members if k in topic_of_key}
        if len(topics) == 1 and key[:3] not in ("gh:", "hf:") and len(members) >= 2:
            t = topics.pop()
            ev = build_event(f"topic:{t}", all_items)
            em = (emergent or {}).get(t)
            if em is not None:
                ev.meta.update(name=em.name, vendor=em.vendor, region_locked=em.region_locked, emergent=True)
            ev.meta.update(ctx.get(t, {}))
            ev.title = f"话题：{display(t, ev.meta)}（{len(all_items)} 条讨论）"
            ev.entities = [t]
            events.append(ev)
            continue
        events.append(build_event(key, all_items))
    events.sort(key=lambda e: e.first_seen)
    return events


def _is_project_group(key: str, items: list[RawItem]) -> bool:
    """Repos, Show HN, Product Hunt launches (and policy pages): they keep their own identity."""
    if key[:3] in ("gh:", "hf:"):
        return True
    first = sorted(items, key=_order)[0]
    if first.source in ("producthunt", "github", "huggingface", "appstore", "policy_watch"):
        return True
    return first.title.lower().startswith(("show hn", "launch hn"))


def _group_topic(key: str, items: list[RawItem], emergent: dict | None = None) -> str | None:
    """Topic for a canonical group; products (repos, Show HN, Product Hunt) keep their own identity."""
    if _is_project_group(key, items):
        return None
    return topic_of(sorted(items, key=_order)[0].title, emergent)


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
