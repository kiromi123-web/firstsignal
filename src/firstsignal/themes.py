"""Themes: one kind of thing happening around one vendor ("Claude 封号", "ChatGPT 代充").

A ban wave or a run of 代充/成品号 posts is one signal, but the posts rarely name a model ("Claude 又开始封号了",
"Anthropic 风控收紧", "Claude 成品号 Max/Ultra"), so topics.py (which keys on model names) leaves each post its
own event: on 2026-12-20 the tech feed carried ~90 single-tweet events about the Claude ban wave.

A theme key is "<vendor>-<kind>" ("claude-ban", "gpt-resale", "ai-resale" for posts naming several vendors or
just "AI"). The same guard as topics.py: a post is tagged only when it resolves to exactly ONE (vendor, kind);
kind words pair with the nearest vendor in the same clause, so "Gemini 要绕 IP，Claude 易封号" is a Claude ban post
and "Claude 封号，GPT/Gemini 代充" is a 代充 ad (selling is what the post does; the ban is the hook).
"""

from __future__ import annotations

import re

# vendor id (= topics.py family, so region lock / vendor name carry over) → (pattern, display, vendor, region_locked)
VENDORS: dict[str, tuple[re.Pattern, str, str, bool]] = {
    # common misspellings count: "目前 Cluade 支付还有什么方式吗？"
    "claude": (re.compile(r"(?<![a-z])(?:claude|anthropic|cluade|calude|cladue|claud|antropic|anthropics)(?![a-z])"
                          r"|a社|a 社|克劳德", re.I), "Claude", "Anthropic", True),
    "gpt": (re.compile(r"(?<![a-z])(?:chatgpt|gpt|openai|codex|sora)(?![a-z])", re.I), "ChatGPT", "OpenAI", True),
    "gemini": (re.compile(r"(?<![a-z])(?:gemini|google ?ai|antigravity|veo)(?![a-z])|谷歌 ?ai", re.I), "Gemini", "Google", True),
    "grok": (re.compile(r"(?<![a-z])(?:grok|xai|supergrok)(?![a-z])", re.I), "Grok", "xAI", True),
    "cursor": (re.compile(r"(?<![a-z])cursor(?![a-z])", re.I), "Cursor", "Cursor", False),
    "midjourney": (re.compile(r"(?<![a-z])midjourney(?![a-z])", re.I), "Midjourney", "Midjourney", False),
}
# posts about overseas AI subscriptions in general ("AI 代充", "海外 AI 会员") → the generic vendor "ai"
_GENERIC_AI = re.compile(r"(?<![a-z])ai(?![a-z])|人工智能|大模型", re.I)
GENERIC = "ai"

KINDS: dict[str, tuple[re.Pattern, str]] = {
    # account bans / tightened risk control
    "ban": (re.compile(
        r"封号|被封|封禁|封停|封掉|封了|秒封|狂封|乱封|误封|扫号|大封|一波封|说封就封|封中国|封华人|封国内|封大陆|封杀账号|解封|防封|风控|号没了"
        r"|账号\s?(?:被)?\s?(?:停用|hold|冻结)"
        r"|(?:accounts?|users?)\b.{0,20}\b(?:banned|suspended|terminated|disabled)\b"
        r"|\b(?:banned|suspended|terminated)\b.{0,20}\baccounts?\b|\bban ?wave\b|\baccount (?:ban|suspension)s?\b", re.I),
        "封号/风控收紧"),
    # paid channels around the official checkout: resellers, relays, shared seats, payment workarounds
    "resale": (re.compile(
        r"代充|代付|代开|代订|代注册|代购会员|成品号|卖号|出号|号商|号池|账号出售|出售.{0,6}账号|共享号|独享号|月抛|日抛"
        r"|中转站|中转(?:服务|平台|渠道|api|key)|(?:api|token|模型|claude|gpt|gemini|codex|cc)\s?中转|[做搞]中转|拼车|合租|车队|卡网|充值站|兑换码|礼品卡|虚拟卡|外币卡|海外卡|代过|接码"
        r"|(?:支付|付款)(?:还有什么|有什么|的)?(?:方式|渠道|办法)|(?:怎么|如何)(?:订阅|付款|支付|充值)|\bresell(?:er|ing)?\b", re.I),
        "代充/成品号/中转"),
}
PRIORITY = ("resale", "ban")  # a post that sells accounts "because Claude bans" is a 代充 post

# "Gemini 不封号", "GPT 不会封号", "没被封": a comparison with someone else's bans, not a ban
# "Gemini 不封号", "GPT 不会封号": a comparison with someone else's bans, not a ban. Not a negation:
# "有没有封号的风险" (a question), "没有被封号" / "不被封号" (surviving / avoiding the wave is about the wave)
_NEGATED = re.compile(r"(?<!有)(?:不|没|没有|不会|不怕|不用担心)\s?$")
# a handle is not a mention: "@grok 他是在做代付吗", "@88ai_claude"; links carry vendor names too
_NOISE = re.compile(r"@[A-Za-z0-9_]+|https?://\S+")
# someone's own product ("做了个…API 中转", "[产品自荐] 担心 Claude 封号？…") keeps its own event, as in topics.py
_OWN_PRODUCT = re.compile(r"自荐|分享创造|show hn|launch hn|\bi (?:built|made)\b|(?:我|自己)?(?:做|写|开发|搭)了(?:一)?个|开源了", re.I)
_PRODUCT_NODES = {"create"}  # V2EX 分享创造

_CLAUSE = re.compile(r"[。！？!?\n；;，,|｜]+")
_SENTENCE = re.compile(r"[。！？!?\n]+")
# short-form sources: the title is the first line of the post, the theme is often in the next one
TEXT_SOURCES = {"x", "v2ex", "telegram", "reddit_arctic", "reddit", "linuxdo", "bluesky", "mastodon"}
TEXT_HEAD = 280


def _vendor_spans(text: str) -> list[tuple[int, str]]:
    return sorted((m.start(), v) for v, (rx, *_) in VENDORS.items() for m in rx.finditer(text))


_WORD = re.compile(r"[A-Za-z][A-Za-z0-9.]*|[\u4e00-\u9fff]{2,}")


def _subject(line: str) -> str | None:
    """The vendor if it is the first product named in the line: "结帖：Claude 账号无法恢复" → claude;
    "Kimi新模型又在Claude基准面前栽跟头" → None (Kimi is the subject)."""
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9.]+", line or ""):
        w = m.group(0)
        if w.lower() in ("ai", "the", "a", "my", "i", "new"):
            continue
        return next((v for v, (rx, *_) in VENDORS.items() if rx.fullmatch(w)), None)
    return None


def pairs(text: str, strict: bool = False) -> set[tuple[str, str]]:
    """Every (vendor, kind) the text names. A kind word pairs with the vendor named before it in its clause (the
    first one after it if none is), all of them when several are; failing
    that, the one vendor of its sentence, of the whole text, or of the first line (the post's subject).
    `strict` (a post's body): a kind word paired only through the whole text or the first line counts once it
    comes twice, or when that vendor is the first product the first line names; one aside ("Kimi 又在 Claude 基准面前栽跟头……别人封号它却还在追") is not what the post is about."""
    text = _NOISE.sub(" ", text or "")
    found: set[tuple[str, str]] = set()
    weak: dict[tuple[str, str], int] = {}
    whole = {v for _, v in _vendor_spans(text)}
    subject = _subject(text.split("\n", 1)[0])
    first = {v for _, v in _vendor_spans(text.split("\n", 1)[0])}
    for sentence in _SENTENCE.split(text):
        in_sentence = {v for _, v in _vendor_spans(sentence)}
        for clause in _CLAUSE.split(sentence):
            vs = _vendor_spans(clause)
            for kind, (rx, _) in KINDS.items():
                for m in rx.finditer(clause):
                    if kind == "ban" and not m.group(0).startswith("被") and _NEGATED.search(clause[max(0, m.start() - 6):m.start()]):
                        continue
                    if vs:
                        before = {v for p, v in vs if p < m.start()}
                        if kind == "resale" and len({v for _, v in vs}) > 1:
                            found.add((GENERIC, kind))  # "GPT、Gemini 代充"
                        elif len(before) > 1:
                            found.update((v, kind) for v in before)  # "Claude 和 Gemini 都在封号": two stories
                        else:
                            found.add((before.pop() if before else vs[0][1] if vs[0][0] > m.start() else
                                       min(vs, key=lambda s: abs(s[0] - m.start()))[1], kind))
                    elif kind == "resale" and len(in_sentence) > 1:
                        found.add((GENERIC, kind))
                    elif len(in_sentence) == 1:
                        found.add((next(iter(in_sentence)), kind))
                    elif one := next((iter(c) for c in (whole, first) if len(c) == 1), None):
                        p = (next(one), kind)
                        weak[p] = weak.get(p, 0) + 1
                    elif kind == "resale" and (len(whole) > 1 or _GENERIC_AI.search(text)):
                        weak[(GENERIC, kind)] = weak.get((GENERIC, kind), 0) + 1
    return found | {p for p, n in weak.items() if not strict or n >= 2 or p[0] == subject}


def theme_in(text: str, strict: bool = False) -> str | None:
    """The single theme key of a text, or None (nothing, or several unrelated things)."""
    p = pairs(text, strict)
    if not p:
        return None
    kind = next(k for k in PRIORITY if any(pk == k for _, pk in p))
    vendors = {v for v, k in p if k == kind}
    if len(vendors) > 1:
        if kind != "resale":
            return None  # "Claude 和 Gemini 都在封号": two stories
        vendors = {GENERIC}
    return f"{vendors.pop()}-{kind}"


def theme_of_item(title: str, text: str = "", source: str = "", metrics: dict | None = None) -> tuple[str | None, bool]:
    """(theme key, named in the title). The body is read only for short posts whose title holds none."""
    if _OWN_PRODUCT.search(title or "") or (metrics or {}).get("node") in _PRODUCT_NODES:
        return None, False
    t = theme_in(title)
    if t or source not in TEXT_SOURCES or not text:
        return t, bool(t)
    head = (text or "")[:TEXT_HEAD]
    return theme_in(f"{title}\n{head}" if not head.startswith((title or "").strip()[:20]) else head, strict=True), False


def may_have_theme(title: str, text: str = "") -> bool:
    """Cheap pre-check: does the post contain any kind word at all."""
    t = f"{title}\n{(text or '')[:TEXT_HEAD]}"
    return any(rx.search(t) for rx, _ in KINDS.values())


def is_theme(key: str) -> bool:
    v, _, kind = key.rpartition("-")
    return kind in KINDS and v in (set(VENDORS) | {GENERIC})


def meta(key: str) -> dict:
    v, _, kind = key.rpartition("-")
    if v == GENERIC:
        name, vendor, locked = "境外 AI", None, True
    else:
        _, name, vendor, locked = VENDORS[v]
    return {"name": f"{name} {KINDS[kind][1]}", "vendor": vendor, "region_locked": locked, "theme": kind}

