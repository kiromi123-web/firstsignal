"""Topic detection: map an item to a frontier-model / AI-product topic key (e.g. "gpt-6.3-astra").

Many posts about one launch ("GPT-6.3 Astra is a beast…", "6.3 Astra 作品…", "不降智 GPT 6.3 中转") are one
signal, not 30. Only titles naming exactly ONE known topic are tagged, so an indie product that merely
mentions several models keeps its own identity.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from .emergent import EmergentTopic

# family → (regex, region_locked). Region-locked = vendor does not serve mainland China directly,
# so every new paid capability implies an access/payment barrier for Chinese users.
_FAMILIES: list[tuple[str, re.Pattern, bool]] = [
    ("gpt", re.compile(r"(?<![a-z0-9])(?:gpt|chatgpt)[- ]?(\d+(?:\.\d+)?)?(?:[- ]?(astra|mini|pro|nano|turbo|codex|image))?", re.I), True),
    ("gpt", re.compile(r"(?<![a-z0-9.])(\d+\.\d+)[- ](astra)(?![a-z])", re.I), True),
    # "GPT Astra 6.3", "Codex Astra 6.3 ultra", "Astra 6.3": same model, version written after the name.
    # Bare "Astra" needs a 5.x–7.x version so Google's Project Astra / Astra DB stay out.
    ("gpt", re.compile(r"(?<![a-z0-9])(?:(?:chat)?gpt[- ]?|codex[- ])?(astra)[- ]?([5-7]\.\d+)(?![\d.])", re.I), True),
    ("sora", re.compile(r"(?<![a-z])sora[- ]?(\d+)?", re.I), True),
    ("codex", re.compile(r"(?<![a-z])codex(?![a-z])", re.I), True),
    ("claude", re.compile(r"(?<![a-z])claude[- ](opus|sonnet|haiku|fable|code|duet)(?:[- ](\d+(?:\.\d+)?))?", re.I), True),
    ("gemini", re.compile(r"(?<![a-z])gemini[- ]?(\d+(?:\.\d+)?)?[- ]?(pro|flash|ultra|neon|agent|live|app|cli)?", re.I), True),
    ("veo", re.compile(r"(?<![a-z])veo[- ]?(\d+)?", re.I), True),
    ("grok", re.compile(r"(?<![a-z])grok[- ]?(\d+(?:\.\d+)?)?", re.I), True),
    ("deepseek", re.compile(r"(?<![a-z])deepseek[- ]?(v\d+(?:\.\d+)?|r\d+)?", re.I), False),
    ("kling", re.compile(r"(?<![a-z])kling[- ]?(\d+(?:\.\d+)?)?", re.I), False),
]


# Surnames that collide with a family name: "JetBrains interviews Andreas Kling about Ladybird" is not Kling AI.
_PERSONS = re.compile(r"\bandreas\s+kling\b", re.I)
# A capitalised word right before the name reads as a first name ("Martin Kling") unless the title is about AI video.
_FIRST_NAME = re.compile(r"(?:^|[\s(\"'])([A-Z][a-z]{2,14})\s+$")
_NOT_FIRST = {"Try", "Trying", "Tried", "Use", "Using", "Used", "With", "And", "New", "Via", "Meet", "How", "Why",
              "Is", "Does", "Vs", "Than", "Like", "From", "Testing", "Tested", "Made", "Make", "The", "Our", "My", "Free"}
_KLING_CONTEXT = re.compile(r"\bai\b|video|视频|可灵|快手|kuaishou|model|模型|生成|generat|text[- ]to|image[- ]to|"
                            r"prompt|提示词|动画|anim|clip|astra|veo|sora|runway", re.I)
_PERSON_FAMILIES = {"kling"}


def _is_person(fam: str, text: str, m: re.Match) -> bool:
    if fam not in _PERSON_FAMILIES:
        return False
    if _PERSONS.search(text):
        return True
    fm = _FIRST_NAME.search(text[:m.start()])
    return bool(fm and fm.group(1) not in _NOT_FIRST and not m.group(1) and not _KLING_CONTEXT.search(text))


def _key(fam: str, groups: tuple) -> str:
    parts = [g.lower() for g in groups if g]
    # "astra 6.3" → version first, like every other key ("gpt-6.3-astra")
    parts.sort(key=lambda g: 0 if g[0].isdigit() else 1)
    return "-".join(dict.fromkeys([fam] + parts))


def _less_specific(k: str, o: str) -> bool:
    """"gpt" ⊂ "gpt-6.3", "gpt-astra" ⊂ "gpt-6.3-astra" (same family, a subset of the parts)."""
    ks, os_ = k.split("-"), o.split("-")
    return k != o and ks[0] == os_[0] and set(ks) < set(os_)


def family_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of known-family mentions ("GPT-6.3 Astra"), so emergent detection skips them."""
    return [m.span() for _, rx, _ in _FAMILIES for m in rx.finditer(text or "")]


def topics_in(text: str, emergent: Mapping[str, "EmergentTopic"] | None = None) -> set[str]:
    """All topic keys named in a piece of text (known families + emergent product names)."""
    found: set[str] = set()
    text = text or ""
    for fam, rx, _ in _FAMILIES:
        for m in rx.finditer(text):
            if not _is_person(fam, text, m):
                found.add(_key(fam, m.groups()))
    # "gpt-6.3-codex" is the coding build of the GPT-6.3 release → the GPT-6.3 topic
    found = {re.sub(r"^(gpt-\d+(?:\.\d+)?)-codex$", r"\1", k) for k in found}
    # "gpt" alone is implied by "gpt-6.3"; keep the most specific key per family
    found -= {k for k in found if any(_less_specific(k, o) for o in found)}
    # "Codex 里的 GPT-6.3 Astra": a versioned GPT model run inside Codex is about that model, not the Codex app
    if "codex" in found and any(re.match(r"gpt-\d", k) for k in found):
        found.discard("codex")
    if emergent:
        from .emergent import clean_title
        clean = clean_title(text)
        named = {k for k, t in emergent.items() if t.pattern.search(clean)}
        if named:
            # "ChatGPT Skydive" / "Codex Skydive": the product beats a bare family mention
            found = {k for k in found if "-" in k} | named
    return found


def topic_of(title: str, emergent: Mapping[str, "EmergentTopic"] | None = None) -> str | None:
    """Topic key if the title names exactly one topic (after collapsing family-only mentions)."""
    t = topics_in(title, emergent)
    return next(iter(t)) if len(t) == 1 else None


def item_topics(it, emergent: Mapping[str, "EmergentTopic"] | None = None) -> set[str]:
    """topics_in() for a post rather than a bare title. The difference is in project topics (a hot repo's
    name, repo_topics.py), which need more than the name: a post about another thing called Orca does not
    name the topic, and the model families a project lists in its own description are its context, not a
    second topic ("用 Claude Code 的朋友，如果装了 Orca…" is an Orca post). Without project topics this is
    exactly topics_in(title, emergent)."""
    title = it.title or ""
    projects = [k for k, t in (emergent or {}).items() if t.repo]
    if not projects:
        return topics_in(title, emergent)
    from . import repo_topics
    from .emergent import clean_title
    clean = clean_title(title)
    other = {k for k in projects if emergent[k].pattern.search(clean) and not repo_topics.about(it, emergent[k])}
    known = {k: t for k, t in emergent.items() if k not in other} if other else emergent
    return repo_topics.own_ecosystem(topics_in(title, known), known)


def topic_of_item(it, emergent: Mapping[str, "EmergentTopic"] | None = None) -> str | None:
    """Topic key if the post names exactly one topic (see item_topics)."""
    t = item_topics(it, emergent)
    return next(iter(t)) if len(t) == 1 else None


def is_region_locked(topic_key: str, meta: Mapping | None = None) -> bool:
    if meta and "region_locked" in meta:
        return bool(meta["region_locked"])
    from . import themes
    if themes.is_theme(topic_key):
        return bool(themes.meta(topic_key)["region_locked"])
    fam = topic_key.split("-", 1)[0]
    return any(f == fam and locked for f, _, locked in _FAMILIES)


def topic_context(items, emergent: Mapping[str, "EmergentTopic"] | None = None) -> dict[str, dict]:
    """Per topic key: every source / Chinese platform / open-source alternative mentioning it.

    `items` may span boards (douyin/zhihu chatter lives on the cn board) and include project items
    (GitHub repos, Show HN, Product Hunt) that keep their own events but still prove the topic."""
    from .emergent import ALT_RE, ZH_SOURCES, _CJK
    from .normalize import canonical_key
    own_repo = {k: f"gh:{t.repo.lower()}" for k, t in (emergent or {}).items() if t.repo}
    ctx: dict[str, dict] = {}
    for it in items:
        title = it.title or ""
        for k in item_topics(it, emergent):
            c = ctx.setdefault(k, {"sources": set(), "zh_sources": set(), "alts": {}, "mentions": 0})
            c["mentions"] += 1
            c["sources"].add(it.source)
            if it.source in ZH_SOURCES or _CJK.search(title):
                c["zh_sources"].add(it.source)
            if k in own_repo and canonical_key(it.url) == own_repo[k]:
                continue  # a project's own repo ("open-source alternative to …") is no clone of the project
            if ALT_RE.search(title) and _is_project(it):
                name = _project_name(it)
                c["alts"].setdefault(name.lower(), name)
    return {k: {"sources": sorted(c["sources"]), "zh_sources": sorted(c["zh_sources"]),
                "alts": sorted(c["alts"].values()), "mentions": c["mentions"]} for k, c in ctx.items()}


def _is_project(it) -> bool:
    t = (it.title or "").lower()
    return (it.source in ("github", "producthunt", "huggingface", "trustmrr") or t.startswith(("show hn", "launch hn"))
            or bool(re.search(r"\bi (?:built|made|open[- ]?sourced|recreated)\b|开源了", t)))


def _project_name(it) -> str:
    t = it.title or ""
    if it.source == "github" and (m := re.match(r"[\w.-]+/([\w.-]+)", t)):
        return m.group(1)
    t = re.sub(r"^(?:show|launch) hn:\s*", "", t, flags=re.I)
    t = re.sub(r"^i (?:just )?(?:built|made|open[- ]?sourced|recreated)\s+(?:an?\s+|my\s+)?", "", t, flags=re.I)
    seg = re.split(r"\s*(?::|–|—| - |,|，|：)\s*", t, maxsplit=1)[0].strip()
    return seg if len(seg) <= 40 else seg[:38].rstrip() + "…"


VENDOR = {"gpt": "OpenAI", "sora": "OpenAI", "codex": "OpenAI", "claude": "Anthropic", "gemini": "Google",
          "veo": "Google", "grok": "xAI", "deepseek": "DeepSeek", "kling": "快手"}


def fold_key(topic_key: str, meta: Mapping | None = None) -> str | None:
    """Vendor whose region-locked topics fold together in the feed ("GPT-6.3 Astra" + "Codex" → OpenAI).

    Different products of one vendor keep their own events and scores; the feed shows them as one card
    with "同类 N 条" so three OpenAI cards in a row read as one wave. None = not folded.
    Themes (a ban wave, 代充 posts) are not a product of the vendor and never fold under its launches."""
    from . import themes
    if themes.is_theme(topic_key) or not is_region_locked(topic_key, meta):
        return None
    if meta and meta.get("vendor"):
        return str(meta["vendor"])
    return VENDOR.get(topic_key.split("-", 1)[0])


def display(topic_key: str, meta: Mapping | None = None) -> str:
    if meta and meta.get("name"):
        return meta["name"]
    from . import themes
    if themes.is_theme(topic_key):
        return themes.meta(topic_key)["name"]
    fam, _, rest = topic_key.partition("-")
    name = {"gpt": "GPT", "claude": "Claude", "gemini": "Gemini", "grok": "Grok", "sora": "Sora",
            "veo": "Veo", "codex": "Codex", "deepseek": "DeepSeek", "kling": "Kling"}.get(fam, fam)
    return f"{name} {rest.replace('-', ' ').title()}".strip() if rest else name
