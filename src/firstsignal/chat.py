"""In-dashboard AI chat about the collected intel ("问问 AI" side panel).

Engines
  stream  Native streaming (default): OpenRouter SSE `delta.reasoning` / Anthropic `thinking_delta`, so the
          panel shows the model's thinking live instead of a blank wait.
  dsh     DeepSeek Harness (deepseek-harness-sdk) — default when installed. Runs the `sdk-minimal`
          profile with every tool removed (no shell, subprocess, terminal, file tools; read-only
          sandbox) and routes models through dsh's pi-ai adapter (OpenRouter + FerryAI).
  direct  Plain HTTPS to OpenAI-compatible / Anthropic Messages endpoints (fallback, tests).

Security: the dashboard has no login, so chat requires FS_CHAT_TOKEN and is rate limited.
The model never gets tools — intel context is injected as text by this module.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from typing import AsyncIterator

import httpx

log = logging.getLogger("firstsignal.chat")

PROVIDERS: dict[str, dict[str, Any]] = {
    "openrouter": {"api": "openai-completions", "base": "https://openrouter.ai/api/v1",
                   "key_env": ["OPENROUTER_API_KEY"], "display": "OpenRouter"},
    "ferryai": {"api": "anthropic-messages", "base": "https://ferryai.net",
                "key_env": ["FERRYAI_API_KEY", "FS_LLM_API_KEY"], "display": "FerryAI"},
}
DEFAULT_MODELS: list[dict[str, Any]] = [
    {"id": "deepseek-flash", "label": "DeepSeek V4.1 Flash", "provider": "openrouter",
     "model": "deepseek/deepseek-v4.1-flash-1214", "note": "快 · 便宜", "context": 1_000_000},
    {"id": "claude-opus", "label": "Claude Opus 5.5", "provider": "ferryai",
     "model": "claude-opus-5-5", "note": "深度推理 · 较慢", "context": 200_000},
]

SYSTEM_PROMPT = (
    "Always think in Simplified Chinese: your internal reasoning/thinking must be written in Chinese (中文思考), not English.\n"
    "你是 FirstSignal 情报雷达的分析搭档，服务一位做技术+流量项目的中国创业者。"
    "用户会把雷达抓到的情报（科技应用 / 股票 / 加密货币三个板块）带进对话，你要基于这些情报帮他判断："
    "是不是真机会、国内能不能落地、门槛差在哪、多久会被抹平、第一步怎么验证。\n"
    "规则：\n"
    "1. 用中文，像合伙人一样直接，先给结论再给理由；观点鲜明，可以反驳用户。\n"
    "2. 只基于提供的情报和公认常识；情报里没有的事实要明确说「情报里没有，需要核实」，不要编造数字、链接或来源。\n"
    "3. 区分「已核实」与「作者自述」；收入数字保留原币种。\n"
    "4. 股票板块只做事件解读，不给买入/卖出/持有/目标价/仓位建议；加密板块只做事件解读，不给交易建议，不提供交易或出入金渠道。\n"
    "5. 灰色需求（中转、代充、代付等）只分析需求与风险，给合规的替代路径，不提供规避风控、批量注册、洗钱跑分等操作方法。\n"
    "6. 回答控制在必要长度，善用短列表；需要行动时给出可在 7 天内验证的具体步骤。\n"
    "7. 指代用户所在市场时一律说「国内」，不写「中国大陆」（情报原文里出现也照此改写）。"
)

def openrouter_provider() -> dict[str, Any]:
    """OpenRouter provider routing: cheapest provider whose median throughput is ≥100 tok/s.
    FS_OPENROUTER_PROVIDER (JSON) overrides, e.g. {"order": ["deepinfra/fp8"], "allow_fallbacks": true}."""
    raw = os.environ.get("FS_OPENROUTER_PROVIDER")
    if raw:
        try:
            v = json.loads(raw)
            if isinstance(v, dict):
                return v
        except ValueError:
            pass
    return {"sort": "price", "preferred_min_throughput": {"p50": 100}, "allow_fallbacks": True}


MAX_MESSAGE = 4000
MAX_CONTEXT = 9000


# ───────────────────────── models ─────────────────────────

def provider_key(provider: str) -> str:
    for env in PROVIDERS.get(provider, {}).get("key_env", []):
        if os.environ.get(env):
            return os.environ[env]
    return ""


def models() -> list[dict[str, Any]]:
    """Configured models whose provider has a key. FS_CHAT_MODELS (JSON list) overrides the defaults."""
    raw = os.environ.get("FS_CHAT_MODELS")
    try:
        lst = json.loads(raw) if raw else DEFAULT_MODELS
    except ValueError:
        log.warning("FS_CHAT_MODELS is not valid JSON; using defaults")
        lst = DEFAULT_MODELS
    return [m for m in lst if m.get("provider") in PROVIDERS and provider_key(m["provider"])]


def get_model(model_id: str | None) -> dict[str, Any] | None:
    ms = models()
    if not ms:
        return None
    return next((m for m in ms if m["id"] == model_id), ms[0])


# ───────────────────────── intel context ─────────────────────────

def _clip(s: Any, n: int) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


BOARD_SORTS = {"hot": "按热度（分数随时间衰减，越久没有新动静越靠后）排序", "score": "按分数排序", "new": "按首次出现时间排序"}


def format_event(ev: dict[str, Any], detail: bool = True, board: str | None = None) -> str:
    x = ev.get("llm") or {}
    head = x.get("headline_zh") or ev.get("title_zh") or ev.get("title")
    board = board or board_label(ev.get("board") or "tech")
    lines = [f"■ {head}", f"  分数 {ev.get('score', 0):.0f} · {ev.get('barrier_type')} · {board} · 首发 {ev.get('first_source')} "
             f"{_clip(ev.get('first_seen'), 16)}"]
    if ev.get("title") and ev.get("title") != head:
        lines.append(f"  原文标题：{_clip(ev['title'], 160)}")
    for k, label in (("one_liner_zh", "一句话"), ("claim_status", "可信度"), ("barrier_desc_zh", "门槛"),
                     ("what_happened_zh", "发生了什么"), ("why_matters_zh", "为什么重要"), ("risk_zh", "风险"),
                     ("affected_zh", "相关标的")):
        if x.get(k):
            lines.append(f"  {label}：{_clip(x[k], 400 if detail else 120)}")
    if not detail:
        return "\n".join(lines)
    for k, label in (("bridge_ideas_zh", "落地思路"), ("watch_points_zh", "后续节点")):
        if x.get(k):
            lines.append(f"  {label}：" + "；".join(_clip(i, 200) for i in x[k][:4]))
    zh = x.get("zh_check")
    if zh:
        lines.append(f"  中文扩散：V2EX「{zh.get('term')}」{zh.get('total')} 帖")
    if ev.get("reasons"):
        lines.append("  打分依据：" + "；".join(_clip(r, 90) for r in ev["reasons"][:8]))
    for it in (ev.get("items") or [])[:8]:
        lines.append(f"  - [{it.get('source')}] {_clip(it.get('title'), 140)} ({_clip(it.get('published_at'), 16)}) {it.get('url')}")
    return "\n".join(lines)


def board_label(board: str, conn: Any = None) -> str:
    """Built-in boards by their label. A custom board ("u:<id>") by its own name when `conn` is given: a
    常驻板块 is on every user's screen under that name, and to most of them it is not "自建"."""
    from .markets import BOARDS
    if board in BOARDS:
        return BOARDS[board]
    if conn is not None and board.startswith("u:") and board[2:].isdigit():
        try:
            row = conn.execute("SELECT name FROM user_boards WHERE id=?", (int(board[2:]),)).fetchone()
        except sqlite3.Error:  # no accounts schema on this database
            row = None
        if row and row[0]:
            return str(row[0])
    return "自建板块"


def build_context(es, ctx: dict[str, Any] | None, allowed_boards: set[str] | None = None) -> tuple[str, str]:
    """Return (label, text) for the page the user is looking at. Empty text = nothing shared."""
    if not ctx or not isinstance(ctx, dict):
        return "", ""
    kind = ctx.get("kind")
    if kind == "event" and ctx.get("id"):
        ev = es.get_event(str(ctx["id"]))
        if not ev or (allowed_boards is not None and (ev.get("board") or "tech") not in allowed_boards):
            return "", ""
        head = (ev.get("llm") or {}).get("headline_zh") or ev.get("title_zh") or ev.get("title")
        name = board_label(ev.get("board") or "tech", getattr(es, "conn", None))
        return _clip(head, 40), "用户正在查看这条情报：\n" + _clip(format_event(ev, board=name), MAX_CONTEXT)
    if kind == "board":
        board = str(ctx.get("board") or "tech")
        if allowed_boards is not None and board not in allowed_boards:
            return "", ""
        # Same order and threshold as the feed the user is looking at (feed.js sends sort + min_score; default 按热度).
        sort = ctx.get("sort") if ctx.get("sort") in BOARD_SORTS else "hot"
        try:
            min_score = float(ctx.get("min_score") or 0)
        except (TypeError, ValueError):
            min_score = 0.0
        evs = es.list_events(board=board, min_score=min_score, limit=30, sort=sort)
        name = board_label(board, getattr(es, "conn", None))
        body = "\n".join(format_event(e, detail=False, board=name) for e in evs)
        how = BOARD_SORTS[sort] + (f"、分数 ≥{min_score:g}" if min_score > 0 else "")
        return f"{name}情报流（前 {len(evs)} 条）", _clip(f"用户正在查看「{name}」板块情报流，{how}的前 {len(evs)} 条（和用户屏幕上的顺序一致）：\n{body}", MAX_CONTEXT)
    return "", ""


# ───────────────────────── conversations ─────────────────────────

@dataclass
class Conversation:
    id: str
    messages: list[dict[str, str]] = field(default_factory=list)  # {"role", "content", "model"}
    sessions: dict[str, str] = field(default_factory=dict)        # model id → dsh session id
    ctx_seen: dict[str, str] = field(default_factory=dict)         # model id → hash of last shared context
    updated: float = field(default_factory=time.time)


class Conversations:
    def __init__(self, ttl: float = 6 * 3600, cap: int = 300):
        self._d: dict[str, Conversation] = {}
        self._lock = threading.Lock()
        self.ttl, self.cap = ttl, cap

    def get(self, cid: str | None) -> Conversation:
        with self._lock:
            now = time.time()
            for k in [k for k, c in self._d.items() if now - c.updated > self.ttl]:
                del self._d[k]
            if cid and cid in self._d:
                c = self._d[cid]
            else:  # unknown ids are never adopted: server-generated ids only
                if len(self._d) >= self.cap:
                    del self._d[min(self._d, key=lambda k: self._d[k].updated)]
                c = Conversation(id=uuid.uuid4().hex[:16])
                self._d[c.id] = c
            c.updated = now
            return c

    def drop(self, cid: str) -> None:
        with self._lock:
            self._d.pop(cid, None)


def compose_turn(conv: Conversation, model_id: str, message: str, ctx_label: str, ctx_text: str,
                 new_session: bool) -> str:
    """What the model sees this turn: changed page context + (on a fresh session) prior transcript + message."""
    parts = []
    h = hashlib.sha1(ctx_text.encode()).hexdigest()[:12] if ctx_text else ""
    if ctx_text and conv.ctx_seen.get(model_id) != h:
        parts.append(f"<intel-context label=\"{ctx_label}\">\n{ctx_text}\n</intel-context>")
        conv.ctx_seen[model_id] = h
    if new_session and conv.messages:
        hist = "\n".join(f"{'用户' if m['role'] == 'user' else '助手'}：{_clip(m['content'], 1200)}"
                         for m in conv.messages[-12:])
        parts.append(f"<earlier-conversation note=\"用户切换了模型，这是之前的对话\">\n{hist}\n</earlier-conversation>")
    parts.append(message)
    return "\n\n".join(parts)


# ───────────────────────── engines ─────────────────────────

class ChatError(RuntimeError):
    pass


class DirectEngine:
    """Stateless HTTPS calls; history is replayed from the Conversation."""
    name = "direct"

    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=180.0)

    def run(self, m: dict[str, Any], conv: Conversation, turn: str) -> tuple[str, str]:
        p = PROVIDERS[m["provider"]]
        key = provider_key(m["provider"])
        hist = [{"role": x["role"], "content": x["content"]} for x in conv.messages[-16:]]
        msgs = hist + [{"role": "user", "content": turn}]
        if p["api"] == "anthropic-messages":
            r = self.client.post(p["base"].rstrip("/") + "/v1/messages",
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                                 json={"model": m["model"], "max_tokens": 4096, "system": SYSTEM_PROMPT,
                                       "messages": msgs})
            if r.status_code >= 400:
                raise ChatError(f"{p['display']} {r.status_code}: {r.text[:200]}")
            blocks = r.json().get("content") or []
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            reasoning = "".join(b.get("thinking", "") for b in blocks if b.get("type") == "thinking")
            return text, reasoning
        r = self.client.post(p["base"].rstrip("/") + "/chat/completions", headers={"Authorization": f"Bearer {key}"},
                             json={"model": m["model"], "max_tokens": 4096, "provider": openrouter_provider(),
                                   "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + msgs})
        if r.status_code >= 400:
            raise ChatError(f"{p['display']} {r.status_code}: {r.text[:200]}")
        msg = r.json()["choices"][0]["message"]
        return msg.get("content") or "", msg.get("reasoning") or msg.get("reasoning_content") or ""


def _sse_json(line: str) -> dict | None:
    if not line.startswith("data:"):
        return None
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


class StreamEngine:
    """Token streaming straight to the providers; yields ("reasoning"|"text", delta) tuples."""
    name = "stream"
    streaming = True

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self.transport = transport

    def _messages(self, conv: Conversation, turn: str) -> list[dict[str, str]]:
        hist = [{"role": x["role"], "content": x["content"]} for x in conv.messages[-16:] if x.get("content")]
        return hist + [{"role": "user", "content": turn}]

    async def stream(self, m: dict[str, Any], conv: Conversation, turn: str) -> AsyncIterator[tuple[str, str]]:
        p = PROVIDERS[m["provider"]]
        key = provider_key(m["provider"])
        msgs = self._messages(conv, turn)
        timeout = httpx.Timeout(connect=15, read=120, write=30, pool=15)
        async with httpx.AsyncClient(timeout=timeout, transport=self.transport) as client:
            if p["api"] == "anthropic-messages":
                body = {"model": m["model"], "max_tokens": int(m.get("max_tokens", 8000)), "stream": True,
                        "system": SYSTEM_PROMPT, "messages": msgs,
                        # Opus 5.x requires adaptive thinking; "summarized" makes the thinking text visible.
                        "thinking": {"type": "adaptive", "display": "summarized"}}
                req = client.stream("POST", p["base"].rstrip("/") + "/v1/messages", json=body,
                                    headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            else:
                body = {"model": m["model"], "max_tokens": int(m.get("max_tokens", 6000)), "stream": True,
                        "reasoning": {"enabled": True}, "provider": openrouter_provider(),
                        "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + msgs}
                req = client.stream("POST", p["base"].rstrip("/") + "/chat/completions", json=body,
                                    headers={"Authorization": f"Bearer {key}"})
            async with req as r:
                if r.status_code >= 400:
                    raise ChatError(f"{p['display']} {r.status_code}: {(await r.aread())[:200].decode('utf-8', 'ignore')}")
                async for line in r.aiter_lines():
                    ev = _sse_json(line)
                    if ev is None:
                        continue
                    if p["api"] == "anthropic-messages":
                        if ev.get("type") == "content_block_delta":
                            d = ev.get("delta") or {}
                            if d.get("type") == "thinking_delta" and d.get("thinking"):
                                yield "reasoning", d["thinking"]
                            elif d.get("type") == "text_delta" and d.get("text"):
                                yield "text", d["text"]
                        elif ev.get("type") == "error":
                            raise ChatError(f"{p['display']}: {(ev.get('error') or {}).get('message', 'stream error')}")
                    else:
                        if ev.get("error"):
                            raise ChatError(f"{p['display']}: {ev['error'].get('message', 'stream error')}")
                        d = ((ev.get("choices") or [{}])[0].get("delta") or {})
                        r_txt = d.get("reasoning") or d.get("reasoning_content")
                        if r_txt:
                            yield "reasoning", r_txt
                        if d.get("content"):
                            yield "text", d["content"]


def dsh_patch(path: Path) -> Path:
    """Tool-less sdk-minimal overlay + pi-ai provider routes for every configured model."""
    routes: dict[str, dict[str, Any]] = {}
    for m in models():
        p = PROVIDERS[m["provider"]]
        r = routes.setdefault(m["provider"], {"displayName": p["display"], "apiKeyEnv": f"FS_DSH_KEY_{m['provider'].upper()}",
                                              "api": p["api"], "baseURL": p["base"], "models": []})
        r["models"].append({"id": m["model"], "name": m["label"], "contextWindow": int(m.get("context", 200_000)),
                            "maxTokens": 8192})
    entries: list[dict[str, Any]] = [{"id": i, "disabled": True}
                                     for i in ("terminal-bash", "terminal-pwsh", "pty", "subprocess", "persistent-bash",
                                               "tool-fs")]
    entries.append({"id": "sandbox-policy", "config": {"mode": "read-only"}})
    entries.append({"insert": [{"id": "llm-pi-ai", "name": "@deepseek-ai/dsh-llm-pi-ai", "inject": ["llm"],
                                "config": {"providers": routes}}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")  # JSON ⊂ YAML
    return path


class DshEngine:
    """One long-lived dsh runtime per model; dsh owns the conversation state (sessions)."""
    name = "dsh"

    def __init__(self, home: str | Path):
        from deepseek_harness import DeepSeekHarness  # noqa: F401  (import check)
        self.home = Path(home)
        self.ws = self.home / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)
        self._h: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _env(self) -> None:
        os.environ["DSH_HOME"] = str(self.home)
        os.environ["DSH_SYSTEM_PROMPT"] = SYSTEM_PROMPT
        for prov in PROVIDERS:
            if provider_key(prov):
                os.environ[f"FS_DSH_KEY_{prov.upper()}"] = provider_key(prov)

    def _harness(self, m: dict[str, Any]):
        from deepseek_harness import DeepSeekHarness
        with self._guard:
            if m["id"] not in self._h:
                self._env()
                patch = dsh_patch(self.home / "firstsignal.patch.yml")
                h = DeepSeekHarness(cwd=str(self.ws), profile="sdk-minimal", patches=(str(patch),),
                                    provider=m["provider"], model=m["model"], max_tokens=8192)
                h.start()
                self._h[m["id"]] = h
                self._locks[m["id"]] = threading.Lock()
            return self._h[m["id"]], self._locks[m["id"]]

    def _reset(self, model_id: str) -> None:
        with self._guard:
            h = self._h.pop(model_id, None)
        if h is not None:
            try:
                h.close()
            except Exception:
                pass

    def run(self, m: dict[str, Any], conv: Conversation, turn: str) -> tuple[str, str]:
        try:
            h, lock = self._harness(m)
            with lock:  # one turn at a time per runtime
                r = h.run(turn, session_id=conv.sessions.get(m["id"]))
        except ChatError:
            raise
        except Exception as e:  # runtime died / protocol error → restart next time
            self._reset(m["id"])
            raise ChatError(f"dsh: {type(e).__name__}: {str(e)[:200]}") from e
        conv.sessions[m["id"]] = r.session_id
        if r.finish_reason == "error":
            err = next((e["data"].get("reason", {}).get("error", {}) for e in r.events if e.get("type") == "turn/end"), {})
            raise ChatError(f"{m['label']}: {err.get('message') or 'error'}")
        reasoning = ""
        for e in r.events:
            if e.get("type") == "assistant/message":
                for b in (e.get("data") or {}).get("message", {}).get("content", []):
                    if b.get("type") == "reasoning":
                        reasoning += b.get("text", "")
        return r.final_response, reasoning

    def close(self) -> None:
        for k in list(self._h):
            self._reset(k)


def make_engine(data_dir: str | Path):
    want = os.environ.get("FS_CHAT_ENGINE", "stream").lower()
    if want == "stream":
        return StreamEngine()
    if want == "dsh":
        try:
            return DshEngine(Path(data_dir) / "dsh")
        except ImportError:
            log.warning("deepseek-harness-sdk not installed; chat falls back to direct HTTP")
    return DirectEngine()


# ───────────────────────── service ─────────────────────────

class RateLimiter:
    def __init__(self, limit: int = 40, window: float = 600):
        self.limit, self.window = limit, window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            ok = len(hits) < self.limit
            if ok:
                hits.append(now)
            self._hits[key] = hits
            return ok


class ChatService:
    def __init__(self, data_dir: str | Path, engine=None):
        self.engine = engine or make_engine(data_dir)
        self.convs = Conversations()
        self.limiter = RateLimiter(int(os.environ.get("FS_CHAT_RATE", "40")))

    @staticmethod
    def token() -> str:
        return os.environ.get("FS_CHAT_TOKEN", "")

    def info(self) -> dict[str, Any]:
        ms = models()
        return {"enabled": bool(self.token() and ms), "engine": self.engine.name, "needs_token": True,
                "models": [{k: m.get(k) for k in ("id", "label", "note")} for m in ms],
                "reason": None if ms and self.token() else ("未配置 FS_CHAT_TOKEN" if ms else "未配置模型 API key")}

    def ask(self, conv_id: str | None, model_id: str | None, message: str, ctx_label: str,
            ctx_text: str) -> dict[str, Any]:
        m = get_model(model_id)
        if m is None:
            raise ChatError("没有可用的模型（检查 OPENROUTER_API_KEY / FS_LLM_API_KEY）")
        conv = self.convs.get(conv_id)
        new_session = self.engine.name == "dsh" and m["id"] not in conv.sessions
        turn = compose_turn(conv, m["id"], message, ctx_label, ctx_text, new_session)
        t0 = time.time()
        text, reasoning = self.engine.run(m, conv, turn)
        conv.messages.append({"role": "user", "content": message, "model": m["id"]})
        conv.messages.append({"role": "assistant", "content": text, "model": m["id"]})
        return {"conversation_id": conv.id, "model": m["id"], "model_label": m["label"], "text": text,
                "reasoning": reasoning, "elapsed": round(time.time() - t0, 1)}

    async def astream(self, conv_id: str | None, model_id: str | None, message: str, ctx_label: str,
                      ctx_text: str) -> AsyncIterator[tuple[str, Any]]:
        """Yield ("start", meta) → ("reasoning"|"text", delta)* → ("final", result). Errors raise ChatError."""
        if not getattr(self.engine, "streaming", False):  # dsh / direct: one blocking call, replayed as deltas
            import asyncio
            res = await asyncio.to_thread(self.ask, conv_id, model_id, message, ctx_label, ctx_text)
            yield "start", {"conversation_id": res["conversation_id"], "model": res["model"], "model_label": res["model_label"]}
            if res["reasoning"]:
                yield "reasoning", res["reasoning"]
            yield "text", res["text"]
            yield "final", res
            return
        m = get_model(model_id)
        if m is None:
            raise ChatError("没有可用的模型（检查 OPENROUTER_API_KEY / FS_LLM_API_KEY）")
        conv = self.convs.get(conv_id)
        # stateless engine resends history every turn → context is tracked per conversation, not per model
        turn = compose_turn(conv, "*", message, ctx_label, ctx_text, new_session=False)
        yield "start", {"conversation_id": conv.id, "model": m["id"], "model_label": m["label"]}
        t0, t_think, text, reasoning = time.time(), None, [], []
        async for kind, delta in self.engine.stream(m, conv, turn):
            if kind == "text" and t_think is None:
                t_think = time.time() - t0
            (text if kind == "text" else reasoning).append(delta)
            yield kind, delta
        full = "".join(text)
        if not full.strip():
            raise ChatError(f"{m['label']} 没有返回内容")
        conv.messages.append({"role": "user", "content": turn, "model": m["id"]})
        conv.messages.append({"role": "assistant", "content": full, "model": m["id"]})
        yield "final", {"conversation_id": conv.id, "model": m["id"], "model_label": m["label"],
                        "elapsed": round(time.time() - t0, 1), "thought_for": round(t_think or 0, 1),
                        "reasoning_chars": len("".join(reasoning))}
