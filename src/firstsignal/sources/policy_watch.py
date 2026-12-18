"""Watch vendor policy / pricing / region pages and emit an item when they change."""

from __future__ import annotations

import difflib
import logging
import os
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

from ..models import RawItem
from ..snapshots import PageSnapshots, text_hash
from ..storage import Store
from ._http import make_client
from .base import Source, register

log = logging.getLogger("firstsignal.policy_watch")

DEFAULT_PAGES: list[dict[str, str]] = [
    {"name": "OpenAI Usage Policies", "url": "https://openai.com/policies/usage-policies/"},
    {"name": "OpenAI Supported Countries", "url": "https://platform.openai.com/docs/supported-countries"},
    {"name": "Anthropic Supported Countries", "url": "https://www.anthropic.com/supported-countries"},
    {"name": "Anthropic News", "url": "https://www.anthropic.com/news"},
    {"name": "Anthropic Usage Policy", "url": "https://www.anthropic.com/legal/aup"},
    {"name": "Gemini API Available Regions", "url": "https://ai.google.dev/gemini-api/docs/available-regions"},
    # Added 2026-12-17. Each URL was fetched twice from the production host: 200, non-empty text, identical
    # between fetches (no per-request noise). Region / payment-country pages first, then pricing.
    {"name": "OpenAI Supported Countries (Help Center)",
     "url": "https://help.openai.com/en/articles/7947663-chatgpt-and-openai-api-supported-countries-and-territories"},
    {"name": "Where Claude Is Available", "url": "https://support.claude.com/en/articles/8461763-where-can-i-access-claude"},
    {"name": "Where Gemini App Is Available", "url": "https://support.google.com/gemini/answer/13575153"},
    {"name": "Stripe Supported Countries", "url": "https://stripe.com/global"},
    {"name": "Paddle Supported Countries",
     "url": "https://www.paddle.com/help/start/intro-to-paddle/which-countries-are-supported-by-paddle"},
    {"name": "Lemon Squeezy Supported Countries",
     "url": "https://docs.lemonsqueezy.com/help/getting-started/supported-countries"},
    {"name": "OpenAI API Pricing", "url": "https://developers.openai.com/api/docs/pricing"},
    {"name": "Codex Pricing", "url": "https://learn.chatgpt.com/docs/pricing"},
    {"name": "Claude Plans Pricing", "url": "https://claude.com/pricing"},
    {"name": "Claude API Pricing", "url": "https://platform.claude.com/docs/en/about-claude/pricing"},
    {"name": "Grok API Models & Pricing", "url": "https://docs.grok.com/developers/models"},
    {"name": "GitHub Copilot Plans", "url": "https://docs.github.com/en/copilot/get-started/plans"},
    {"name": "ElevenLabs Pricing", "url": "https://elevenlabs.io/pricing"},
    {"name": "Perplexity API Pricing", "url": "https://docs.perplexity.ai/docs/getting-started/pricing"},
]
KEYWORDS = [
    "unsupported region", "china", "chinese-controlled", "distillation", "resale",
    "reseller", "waitlist", "price", "rate limit", "effective date",
    "hong kong", "macau", "macao", "taiwan", "supported countries", "available in", "not available",
    "prohibited", "terminate", "suspend", "per million tokens", "pricing",
]
READER_SYSTEM = (Path(__file__).parent.parent / "prompts" / "policy_change.txt").read_text(encoding="utf-8").strip()
READER_DIFF_CHARS = 9000   # what the model gets to read of one change
ITEM_DIFF_LINES = 60       # changed lines kept on the item, for the detail page
_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "head"}
_BLOCK_TAGS = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section",
               "article", "header", "footer", "td", "th", "ul", "ol", "table", "main"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html)
    lines = (re.sub(r"\s+", " ", ln).strip() for ln in "".join(p.parts).splitlines())
    return "\n".join(ln for ln in lines if ln)


def changed_lines(old: str, new: str) -> list[str]:
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
    return [d for d in diff if d[:1] in "+-" and not d.startswith(("+++", "---"))]


def keyword_hits(text: str, keywords: list[str] = KEYWORDS) -> dict[str, int]:
    low = text.lower()
    return {k: low.count(k) for k in keywords if k in low}


def diff_for_reader(old: str, new: str, context: int = 2, max_chars: int = READER_DIFF_CHARS) -> str:
    """Unified diff with a little context (a bare "-$8.00 / +$9.00" does not say which model it is)."""
    lines = [d for d in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=context)
             if not d.startswith(("+++", "---"))]
    text = "\n".join(ln[:400] for ln in lines)
    return text if len(text) <= max_chars else text[:max_chars] + "\n…（差异过长，后面的已截断）"


def only_counters(lines: list[str]) -> bool:
    """Every changed line is a bare long number (request ids, cache-busters): no reading needed."""
    return bool(lines) and all(len(d) > 8 and d[1:].strip().isdigit() for d in lines)


_SPACES = re.compile(r"\s+")


def _squash(s: str) -> str:
    return _SPACES.sub(" ", s).strip().lower()


def read_change(name: str, url: str, old: str, new: str) -> dict[str, Any] | None:
    """Ask the model what changed. None = the call failed or the reply was unusable (retry next run)."""
    from .. import llm
    from ..markets import loads_lenient
    diff = diff_for_reader(old, new)
    try:
        raw = llm._call(f"页面：{name}\n网址：{url}\n\n差异：\n{diff}", system=READER_SYSTEM, max_tokens=900)
        data = loads_lenient(raw)
    except Exception as e:
        log.warning("policy read %s failed: %s: %s", url, type(e).__name__, str(e)[:160])
        return None
    if not isinstance(data, dict) or not isinstance(data.get("substantive"), bool):
        log.warning("policy read %s: unusable reply %r", url, (raw or "")[:120])
        return None
    out: dict[str, Any] = {"substantive": data["substantive"], "reader": "llm"}
    for k in ("kind", "title_zh", "what_zh", "impact_zh", "confidence", "quote"):
        out[k] = str(data.get(k) or "").strip()[:600]
    # The quote must really be in the diff; a change the model cannot point to is not reported.
    out["quote_ok"] = bool(out["quote"]) and _squash(out["quote"]) in _squash(diff)
    if out["substantive"] and not (out["quote_ok"] and out["title_zh"] and out["what_zh"]):
        out["substantive"] = False
        out["demoted"] = "没有给出能在差异里找到的原文，或缺少标题/说明"
    return out


@register
class PolicyWatchSource(Source):
    """Snapshot each page; when the text changed, have the model read the diff and say whether a rule
    really changed (price, plan, region, terms). Only those become items. Without an LLM configured the
    old keyword filter decides instead."""
    name = "policy_watch"
    layer = "fact"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None):
        cfg = config or {}
        self.pages: list[dict[str, str]] = cfg.get("pages", DEFAULT_PAGES)
        self.keywords: list[str] = [k.lower() for k in cfg.get("keywords", KEYWORDS)]
        self.require_keywords: bool = bool(cfg.get("require_keywords", True))
        self.reader: str = str(cfg.get("reader", "auto"))  # auto | llm | keywords
        self.reads_per_page: int = int(cfg.get("reads_per_page", 3))
        if store is None:
            store = Store(cfg.get("db_path") or os.environ.get("FS_DB", "data/firstsignal.db"))
        self.snapshots = PageSnapshots(store)
        self.client = make_client(client)

    def use_llm(self) -> bool:
        if self.reader == "keywords":
            return False
        from .. import llm
        return llm.configured()

    def fetch(self, since: datetime) -> list[RawItem]:
        """Snapshot every page, then read the changes saved since `since` that have no verdict yet
        (so a read that failed last run, or changes from before the reader existed, are picked up)."""
        errors: list[Exception] = []
        for page in self.pages:
            url = page["url"]
            try:
                self.check(url)
            except Exception as e:  # one blocked page must not hide the others
                errors.append(e)
                self.snapshots.record_check(url, "error", f"{type(e).__name__}: {e}"[:300])
                continue
            self.snapshots.record_check(url, "ok")
        items = self.read_pending(since)
        for it in items:
            self.snapshots.record_check(it.url, "changed")
        if errors and len(errors) == len(self.pages):
            raise errors[-1]
        return items

    def check(self, url: str) -> bool:
        """Fetch one page and store a snapshot if its text changed. True = a new snapshot was saved."""
        resp = self.client.get(url)
        resp.raise_for_status()
        text = html_to_text(resp.text)
        if not text:
            return False
        prev = self.snapshots.latest(url)
        if prev is not None and prev[0] == text_hash(text):
            return False
        if prev is not None and only_counters(changed_lines(prev[1], text)):
            return False  # a per-request id in the page: not worth a snapshot every run
        self.snapshots.save(url, text, datetime.now(timezone.utc))
        return True

    def read_pending(self, since: datetime) -> list[RawItem]:
        use_llm = self.use_llm()
        todo: list[tuple[dict[str, str], dict[str, Any], list[str]]] = []
        for page in self.pages:
            for ch in self.snapshots.unread_changes(page["url"], since, self.reads_per_page):
                lines = changed_lines(ch["old"], ch["new"])
                verdict = self._cheap_verdict(ch, lines, use_llm)
                if verdict is not None:
                    self.snapshots.save_read(page["url"], ch["ts"], verdict)
                    if verdict["substantive"]:
                        todo.append((page, ch | {"verdict": verdict}, lines))
                else:
                    todo.append((page, ch, lines))
        # Model calls run in parallel; only this thread touches the store.
        from .. import llm
        need = [t for t in todo if "verdict" not in t[1]]
        got = llm.pmap(lambda t: read_change(t[0].get("name", t[0]["url"]), t[0]["url"], t[1]["old"], t[1]["new"]), need)
        for (page, ch, _), verdict in zip(need, got):
            if verdict is None:
                continue  # no verdict stored → read again next run
            self.snapshots.save_read(page["url"], ch["ts"], verdict)
            ch["verdict"] = verdict
        return [self._item(page, ch, lines) for page, ch, lines in todo
                if ch.get("verdict") and ch["verdict"]["substantive"]]

    def _cheap_verdict(self, ch: dict[str, Any], lines: list[str], use_llm: bool) -> dict[str, Any] | None:
        """Verdicts that need no model call; None = ask the model."""
        if not lines:
            return {"substantive": False, "reader": "rule", "what_zh": "只有空白或格式差异"}
        if ch["seen_before"]:
            return {"substantive": False, "reader": "rule", "what_zh": "页面回到了之前出现过的版本（来回切换）"}
        if only_counters(lines):
            return {"substantive": False, "reader": "rule", "what_zh": "只有页面里的随机编号变了"}
        if use_llm:
            return None
        hits = keyword_hits("\n".join(lines), self.keywords)
        return {"substantive": bool(hits) or not self.require_keywords, "reader": "keywords", "keyword_hits": hits}

    def _item(self, page: dict[str, str], ch: dict[str, Any], lines: list[str]) -> RawItem:
        url, name, v = page["url"], page.get("name", page["url"]), ch["verdict"]
        when = datetime.fromisoformat(ch["ts"])
        metrics: dict[str, Any] = {"page_name": name, "lines_changed": len(lines), "policy_change": True,
                                   "reader": v["reader"]}
        if v["reader"] == "llm":
            title = v["title_zh"]
            text = f"{v['what_zh']}\n对国内使用者：{v['impact_zh'] or '影响不明'}\n（来源：{name} 官方页面，本次共 {len(lines)} 行变动）"
            metrics |= {"change_kind": v["kind"], "confidence": v["confidence"], "quote": v["quote"],
                        "diff": lines[:ITEM_DIFF_LINES]}
        else:
            title, text = f"{name} 页面变更", "\n".join(lines)
            metrics["keyword_hits"] = v.get("keyword_hits") or {}
        return RawItem(source=self.name, layer=self.layer, external_id=f"{url}#{ch['hash'][:12]}", url=url,
                       title=title, text=text, published_at=when, fetched_at=datetime.now(timezone.utc), metrics=metrics)
