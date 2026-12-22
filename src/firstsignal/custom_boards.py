"""User-defined boards (自建板块): "track my industry/topic every day".

Collection per board (default every 6 hours, FS_CUSTOM_INTERVAL_HOURS):
  0. boards with fewer than 3 keywords get AI-suggested zh/en synonyms once (shown, removable)
  1. keyword search on query-capable sources (Google News zh/en, HN, GitHub, V2EX, Brave web+news;
     optional GDELT, arXiv). Brave is billed per request, so it is capped per board per run and per month.
  2. local match against everything the radar already ingested in the last 48h (X, Reddit, 热榜, 公告 …)
Then cluster → rule score (relevance × freshness × authority × heat × cross-source) → cheap LLM judge
(DeepSeek via OpenRouter when configured) with the board's own description as the lens.
Events are stored with board "u:<id>" and ids namespaced per board, so they never collide with built-ins.

常驻板块 (pinned boards): a board an admin pinned (`pinned=1`) is shown to every user next to the built-in
boards. It is the same engine and keeps its "u:<id>" key, so pinning an existing board keeps its events.
A pinned board belongs to nobody (user_id 0): it uses no one's quota, only admins change it, and deleting
the account that created it leaves it alone. When more boards are due than a run takes, pinned ones go first.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from .accounts import Accounts, AuthError, _iso
from .cluster import cluster
from .models import Event, RawItem, ScoreBreakdown
from .redact import redact
from .sources import brave
from .sources import global_news as gn
from .sources._http import aware, make_client

log = logging.getLogger("firstsignal.custom")

SEARCHERS: dict[str, dict[str, Any]] = {
    "google_news": {"label": "Google News（中英文新闻）", "default": True},
    "hackernews": {"label": "Hacker News", "default": True},
    "github": {"label": "GitHub 仓库", "default": True},
    "v2ex": {"label": "V2EX 中文社区", "default": True},
    "brave": {"label": "Brave 搜索（网页 + 新闻）", "default": True},
    "local": {"label": "雷达已抓取内容（X / Reddit / 热榜 / 公告…）", "default": True},
    "gdelt": {"label": "GDELT 全球新闻库（较慢）", "default": False},
    "arxiv": {"label": "arXiv 论文", "default": False},
}
AUTHORITY = {"google_news": 10, "brave": 9, "gdelt": 8, "hackernews": 12, "github": 12, "v2ex": 10, "arxiv": 10,
             "sec_edgar": 16, "cninfo": 16, "hkex_news": 16, "wallstcn_live": 12, "x": 10, "reddit_arctic": 9}
SRC_SHORT = {"google_news": "Google新闻", "hackernews": "HN", "github": "GitHub", "v2ex": "V2EX", "brave": "Brave",
             "local": "雷达库", "gdelt": "GDELT", "arxiv": "arXiv"}
CATEGORIES = ["机会", "风险", "竞品", "政策", "技术", "市场", "融资", "其他"]
MAX_KW = 8
MIN_KW = 3          # fewer keywords than this → AI fills in synonyms (once; removals stick)
AUTO_PER_LANG = 3   # …up to this many per language
INTERVAL_HOURS = 6.0
# Brave: $5 per 1000 requests, $5 free credit a month. Per board per run: the next few keywords in rotation,
# each searched as web + news. A month-wide cap over all boards keeps the bill bounded as boards are added.
BRAVE_PER_RUN = 4
BRAVE_MONTHLY = 800


def board_key(board_id: int) -> str:
    return f"u:{board_id}"


# Tables keyed by event_id that hold data derived from a board's events (titles, cards, briefs, trends, …).
EVENT_DERIVED = ("zh_titles", "cards", "launch_briefs", "launch_reviews", "lead_trends", "launch_projects", "launch_tools")


def purge_board_data(conn, keys: list[str]) -> dict[str, int]:
    """Delete the events of custom boards `keys` ("u:<id>") and everything derived from them. Runs inside the
    caller's transaction; tables that don't exist (yet) are skipped. Returns rows deleted per table."""
    if not keys:
        return {}
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "events" not in have:
        return {}
    marks = ",".join("?" * len(keys))
    sub = f"SELECT id FROM events WHERE board IN ({marks})"
    out = {}
    for t in EVENT_DERIVED:
        if t in have:
            out[t] = conn.execute(f"DELETE FROM {t} WHERE event_id IN ({sub})", keys).rowcount
    out["events"] = conn.execute(f"DELETE FROM events WHERE board IN ({marks})", keys).rowcount
    return out


def _clean_kws(v: Any) -> list[str]:
    if isinstance(v, str):
        v = re.split(r"[,，;；\n]+", v)
    out: list[str] = []
    for k in v or []:
        k = str(k).strip()[:60]
        if k and k.lower() not in {x.lower() for x in out}:
            out.append(k)
    return out[:MAX_KW]


# ───────────── CRUD ─────────────

class Boards:
    def __init__(self, acc: Accounts):
        self.acc, self.conn = acc, acc.conn
        self._migrate()

    def _migrate(self) -> None:
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(user_boards)")}
        if "auto_keywords" in cols:
            return
        with self.conn:
            self.conn.execute("ALTER TABLE user_boards ADD COLUMN auto_keywords TEXT NOT NULL DEFAULT '[]'")
            self.conn.execute("ALTER TABLE user_boards ADD COLUMN auto_kw_at TEXT")
            self.conn.execute("ALTER TABLE user_boards ADD COLUMN last_new INTEGER")
            # Brave arrived as a default searcher: switch it on for boards created before it existed (once).
            for bid, srcs in self.conn.execute("SELECT id, sources FROM user_boards").fetchall():
                lst = json.loads(srcs or "[]")
                if "brave" not in lst:
                    self.conn.execute("UPDATE user_boards SET sources=? WHERE id=?", (json.dumps(lst + ["brave"]), bid))

    def _row(self, r) -> dict[str, Any]:
        d = dict(r)
        for k in ("keywords_en", "keywords_zh", "sources", "auto_keywords"):
            d[k] = json.loads(d.get(k) or "[]")
        d["board"] = board_key(d["id"])
        d["pinned"] = bool(d.get("pinned"))
        return d

    def list(self, user: dict[str, Any] | None, all_users: bool = False) -> list[dict[str, Any]]:
        """A user's own boards; every board (pinned ones included, each with its owner's e-mail) in open mode
        or with all_users. 常驻板块 are nobody's own: see pinned()."""
        if user is None or all_users:
            rows = self.conn.execute("SELECT b.*, u.email AS owner FROM user_boards b LEFT JOIN users u ON u.id=b.user_id ORDER BY b.id")
        else:
            rows = self.conn.execute("SELECT * FROM user_boards WHERE user_id=? AND pinned=0 ORDER BY id", (user["id"],))
        return [self._row(r) for r in rows]

    def pinned(self) -> list[dict[str, Any]]:
        """常驻板块: what every user sees in the navigation after the built-in boards."""
        return [self._row(r) for r in self.conn.execute("SELECT * FROM user_boards WHERE pinned=1 ORDER BY id")]

    def pinned_named(self, name: str, except_id: int = 0) -> dict[str, Any] | None:
        """The pinned board with this name (they are told apart by name: `create_pinned` relies on it)."""
        r = self.conn.execute("SELECT * FROM user_boards WHERE pinned=1 AND lower(name)=lower(?) AND id<>? ORDER BY id LIMIT 1",
                              ((name or "").strip()[:30], except_id)).fetchone()
        return self._row(r) if r else None

    def get(self, bid: int) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM user_boards WHERE id=?", (bid,)).fetchone()
        return self._row(r) if r else None

    def owned(self, bid: int, user: dict[str, Any] | None) -> dict[str, Any]:
        """The board, if `user` may change it: their own, or any board for an admin / in open mode. A pinned
        board is no user's own — to a normal user it is as untouchable as somebody else's board."""
        b = self.get(bid)
        if b is None or (user is not None and user.get("role") != "admin" and (b["pinned"] or b["user_id"] != user["id"])):
            raise AuthError("板块不存在", 404)
        return b

    def _check_quota(self, user: dict[str, Any]) -> None:
        limit = int(self.acc.entitlements(user)["custom_boards"])
        n = self.conn.execute("SELECT COUNT(*) FROM user_boards WHERE user_id=? AND pinned=0", (user["id"],)).fetchone()[0]
        if n >= limit:
            raise AuthError(f"每人最多新建 {limit} 个自建板块，删掉不用的板块后可以再建", 403)

    @staticmethod
    def _new_fields(name: str, description: str, keywords_en, keywords_zh, sources) -> tuple[str, str, str, str, str]:
        """Validated column values of a new board: name, description, keywords_en, keywords_zh, sources."""
        name = (name or "").strip()[:30]
        if not name:
            raise AuthError("板块名称不能为空")
        kw_en, kw_zh = _clean_kws(keywords_en), _clean_kws(keywords_zh)
        if not kw_en and not kw_zh:
            kw_zh = [name]
        srcs = [s for s in (sources or [k for k, v in SEARCHERS.items() if v["default"]]) if s in SEARCHERS]
        return (name, (description or "").strip()[:500], json.dumps(kw_en, ensure_ascii=False),
                json.dumps(kw_zh, ensure_ascii=False), json.dumps(srcs))

    def create(self, user: dict[str, Any] | None, name: str, description: str = "", keywords_en=None,
               keywords_zh=None, sources=None) -> dict[str, Any]:
        fields = self._new_fields(name, description, keywords_en, keywords_zh, sources)
        if user is not None:
            self._check_quota(user)
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO user_boards (user_id, name, description, keywords_en, keywords_zh, sources, created_at) VALUES (?,?,?,?,?,?,?)",
                (user["id"] if user else 0, *fields, _iso()))
        return self.get(cur.lastrowid)

    # ── 常驻板块 (callers make sure only an admin gets here) ──
    def create_pinned(self, name: str, description: str = "", keywords_en=None, keywords_zh=None,
                      sources=None) -> tuple[dict[str, Any], bool]:
        """A new pinned board → (board, True). If a pinned board of that name exists it is returned untouched
        → (board, False), so repeating the call never makes a second one. One conditional INSERT: two callers
        at the same moment cannot both insert."""
        fields = self._new_fields(name, description, keywords_en, keywords_zh, sources)
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO user_boards (user_id, name, description, keywords_en, keywords_zh, sources, created_at, pinned) "
                "SELECT 0,?,?,?,?,?,?,1 WHERE NOT EXISTS (SELECT 1 FROM user_boards WHERE pinned=1 AND lower(name)=lower(?))",
                (*fields, _iso(), fields[0]))
        if cur.rowcount:
            return self.get(cur.lastrowid), True
        return self.pinned_named(fields[0]), False

    def pin(self, bid: int) -> dict[str, Any]:
        """Make an existing board 常驻. Its events stay where they are (same "u:<id>" key); the board leaves its
        creator (user_id → 0), which frees their quota slot and keeps it out of that account's deletion."""
        b = self.get(bid)
        if b is None:
            raise AuthError("板块不存在", 404)
        with self.conn:
            cur = self.conn.execute(
                "UPDATE user_boards SET pinned=1, user_id=0 WHERE id=? AND NOT EXISTS (SELECT 1 FROM user_boards o "
                "WHERE o.pinned=1 AND o.id<>user_boards.id AND lower(o.name)=lower(user_boards.name))", (bid,))
        if not cur.rowcount:
            dup = self.pinned_named(b["name"], bid)
            raise AuthError(f"已有同名的常驻板块 #{dup['id'] if dup else '?'}「{b['name']}」，先给其中一个改名", 409)
        return self.get(bid)

    def unpin(self, bid: int, owner: dict[str, Any] | None = None) -> dict[str, Any]:
        """Back to an ordinary 自建板块 that belongs to `owner` and counts toward their quota. A pinned board
        has no owner to fall back to, so with accounts in use one must be named; in open mode (no accounts)
        every board is ownerless anyway. Events are kept."""
        b = self.get(bid)
        if b is None:
            raise AuthError("板块不存在", 404)
        if not b["pinned"]:
            return b
        if owner is None and self.acc.users_mode():
            raise AuthError("常驻板块没有所有者：取消常驻时要指定它归哪个账号", 400)
        if owner is not None:
            self._check_quota(owner)
        with self.conn:
            self.conn.execute("UPDATE user_boards SET pinned=0, user_id=? WHERE id=?", (owner["id"] if owner else 0, bid))
        return self.get(bid)

    def update(self, bid: int, user, **f) -> dict[str, Any]:
        old = self.owned(bid, user)
        sets: dict[str, Any] = {}
        if "name" in f and (f["name"] or "").strip():
            sets["name"] = f["name"].strip()[:30]
            if old["pinned"] and self.pinned_named(sets["name"], bid):
                raise AuthError(f"已有同名的常驻板块「{sets['name']}」", 409)
        if "description" in f:
            sets["description"] = (f["description"] or "").strip()[:500]
        for k in ("keywords_en", "keywords_zh"):
            if k in f:
                sets[k] = json.dumps(_clean_kws(f[k]), ensure_ascii=False)
        if "keywords_en" in sets or "keywords_zh" in sets:
            now_kws = {k for lang in ("keywords_en", "keywords_zh")
                       for k in (json.loads(sets[lang]) if lang in sets else old[lang])}
            sets["auto_keywords"] = json.dumps([k for k in old["auto_keywords"] if k in now_kws], ensure_ascii=False)
            if now_kws - set(old["keywords_en"]) - set(old["keywords_zh"]):
                sets["auto_kw_at"] = None  # the user typed new keywords: top up again if still short
            # only deleting keywords (an AI one or their own) never brings suggestions back
        if "sources" in f:
            sets["sources"] = json.dumps([s for s in f["sources"] or [] if s in SEARCHERS])
        if "enabled" in f:
            sets["enabled"] = 1 if f["enabled"] else 0
        if sets:
            with self.conn:
                self.conn.execute(f"UPDATE user_boards SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), bid))
        return self.get(bid)

    def delete(self, bid: int, user) -> None:
        self.owned(bid, user)
        with self.conn:
            self.conn.execute("DELETE FROM user_boards WHERE id=?", (bid,))
            purge_board_data(self.conn, [board_key(bid)])

    def mark(self, bid: int, status: str, count: int | None = None, new: int | None = None) -> None:
        with self.conn:
            self.conn.execute("UPDATE user_boards SET last_run_at=?, last_status=?, last_count=COALESCE(?, last_count), "
                              "last_new=COALESCE(?, last_new) WHERE id=?", (_iso(), redact(status)[:200], count, new, bid))

    def add_auto_keywords(self, bid: int, zh: list[str], en: list[str]) -> dict[str, Any]:
        b = self.get(bid)
        kz, ke = _clean_kws(b["keywords_zh"] + zh), _clean_kws(b["keywords_en"] + en)
        have = {k.lower() for k in b["keywords_zh"] + b["keywords_en"]}
        auto = list(dict.fromkeys(b["auto_keywords"] + [k for k in kz + ke if k.lower() not in have]))
        with self.conn:
            self.conn.execute("UPDATE user_boards SET keywords_zh=?, keywords_en=?, auto_keywords=?, auto_kw_at=? WHERE id=?",
                              (json.dumps(kz, ensure_ascii=False), json.dumps(ke, ensure_ascii=False),
                               json.dumps(auto, ensure_ascii=False), _iso(), bid))
        return self.get(bid)

    def due(self, every_hours: float, limit: int = 10) -> list[dict[str, Any]]:
        """Boards to collect now, longest-waiting first; 常驻板块 before everyone's own when `limit` cuts the list."""
        cutoff = _iso(datetime.now(timezone.utc) - timedelta(hours=every_hours))
        rows = self.conn.execute("""SELECT * FROM user_boards WHERE enabled=1 AND (last_run_at IS NULL OR last_run_at < ?)
                                    ORDER BY pinned DESC, COALESCE(last_run_at, '') LIMIT ?""", (cutoff, limit))
        return [self._row(r) for r in rows]


# ───────────── LLM helpers (cheap model first) ─────────────

def _cheap_llm(system: str, user: str, max_tokens: int = 1200) -> str:
    """DeepSeek Flash via OpenRouter when configured (≈$0.3/M out), else the radar's default LLM."""
    from . import llm
    from .chat import openrouter_provider as chat_provider
    key = os.environ.get("OPENROUTER_API_KEY")
    if key:
        # Reasoning off: this model thinks by default and thinking tokens count against max_tokens
        # (measured 20–400 per call here; on the longer tech-judge prompt they cut the JSON short).
        data = llm._post(llm.shared_client(), "https://openrouter.ai/api/v1/chat/completions",
                         {"Authorization": f"Bearer {key}"},
                         {"model": os.environ.get("FS_CUSTOM_MODEL", "deepseek/deepseek-v4.1-flash-1214"),
                          "max_tokens": max_tokens, "temperature": 0.2, "provider": chat_provider(),
                          "reasoning": {"enabled": False},
                          "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        return data["choices"][0]["message"].get("content") or ""
    if llm.configured():
        return llm._call(user, system=system, max_tokens=max_tokens)
    raise RuntimeError("no LLM configured")


def _json_from(text: str) -> Any:
    from .markets import loads_lenient
    return loads_lenient(text)


def suggest_keywords(name: str, description: str = "") -> dict[str, list[str]]:
    system = ("你是情报检索专家。根据用户想追踪的行业/板块，给出用于新闻与社区搜索的关键词。"
              "要求：英文 4-6 个、中文 4-6 个；具体、可检索（产品名、细分术语、典型事件词），避免过宽的单字词；"
              "只输出 JSON：{\"keywords_en\": [...], \"keywords_zh\": [...]}")
    try:
        d = _json_from(_cheap_llm(system, f"板块：{name}\n说明：{description or '（无）'}", 400)) or {}
    except Exception as e:
        log.warning("keyword suggestion failed: %s", e)
        d = {}
    return {"keywords_en": _clean_kws(d.get("keywords_en")), "keywords_zh": _clean_kws(d.get("keywords_zh")) or [name]}


def _llm_available() -> bool:
    from . import llm
    return bool(os.environ.get("OPENROUTER_API_KEY")) or llm.configured()


def ensure_keywords(board: dict[str, Any], boards: "Boards", suggest: Callable | None = None) -> dict[str, Any]:
    """Boards with fewer than MIN_KW keywords get AI-suggested zh/en synonyms, once.

    "AI短漫剧" alone found ~15 items a day, all from Google News; "AI短剧 / AI漫剧 / AI micro drama" reach the
    rest. Added keywords are listed in `auto_keywords` so the UI marks them and the user can delete them;
    a deleted one does not come back (auto_kw_at stays set until the user types a new keyword)."""
    if board.get("auto_kw_at") or len(board["keywords_zh"]) + len(board["keywords_en"]) >= MIN_KW:
        return board
    if suggest is None and not _llm_available():
        return board
    s = (suggest or suggest_keywords)(board["name"], board.get("description") or "")
    have = {k.lower() for k in board["keywords_zh"] + board["keywords_en"]}
    zh = [k for k in s.get("keywords_zh") or [] if k.lower() not in have][:max(0, AUTO_PER_LANG - len(board["keywords_zh"]))]
    en = [k for k in s.get("keywords_en") or [] if k.lower() not in have][:max(0, AUTO_PER_LANG - len(board["keywords_en"]))]
    if not zh and not en and not (s.get("keywords_zh") or s.get("keywords_en")):
        return board  # the model failed (suggest_keywords swallows errors): try again next run
    log.info("custom board %s: auto keywords zh=%s en=%s", board["id"], zh, en)
    return boards.add_auto_keywords(board["id"], zh, en)


JUDGE_SYSTEM = (
    "你是行业情报分析员。用户在追踪一个自定义板块，下面给你板块定义和一条情报。判断这条情报对该行业从业者/创业者的价值，用中文输出。\n"
    "opportunity_score（0–100）= 与板块的相关度 × 信息价值（新机会、风险、竞品动态、政策变化、技术突破、市场数据）× 时效。"
    "与板块无关或只是关键词巧合 ≤15；泛泛的行业新闻 30–50；可行动的新机会/重大变化 ≥70。\n"
    "不编造事实；收入数字区分自述与核实；不给投资买卖建议。所有中文字段用大白话，不用行话缩写，陌生产品/公司名带一句它是什么。只输出 JSON：{{\"headline_zh\": \"≤28字\", \"one_liner_zh\": \"≤60字\", "
    "\"opportunity_score\": 0-100, \"category\": \"从 [{cats}] 选一\", \"why_matters_zh\": \"为什么值得注意\", "
    "\"watch_points_zh\": [\"1-3 条后续可验证节点\"], \"claim_status\": \"官方/媒体报道/社区讨论/自述\"}}"
)


def judge(ev: Event, board: dict[str, Any]) -> dict[str, Any] | None:
    lines = [f"板块：{board['name']}", f"板块说明：{board.get('description') or '（无）'}",
             f"关键词：{', '.join(board['keywords_zh'] + board['keywords_en'])}", "", f"情报：{ev.title}"]
    for it in ev.items[:5]:
        lines.append(f"- [{it.source}] {it.title} {it.url}\n  {(it.text or '')[:500]}")
    try:
        d = _json_from(_cheap_llm(JUDGE_SYSTEM.format(cats="/".join(CATEGORIES)), "\n".join(lines), 900))
    except Exception as e:
        log.warning("custom judge %s failed: %s", ev.id, e)
        return None
    if not isinstance(d, dict) or not d.get("headline_zh"):
        return None
    try:
        d["opportunity_score"] = max(0, min(100, int(float(d.get("opportunity_score")))))
    except (TypeError, ValueError):
        d["opportunity_score"] = None
    wp = d.get("watch_points_zh") or []
    d["watch_points_zh"] = [wp] if isinstance(wp, str) else [str(x) for x in wp][:3]
    d["board"] = board_key(board["id"])
    return d


# ───────────── collection ─────────────

def _kw_hits(text: str, kws: list[str]) -> list[str]:
    low = text.lower()
    return [k for k in kws if k.lower() in low]


def brave_plan(board: dict[str, Any], now: datetime, per_run: int | None = None) -> list[tuple[str, str, str]]:
    """(keyword, lang, kind) for this run: the next keywords in rotation, each as web + news, ≤ per_run requests.
    Rotation steps every interval so 8 keywords are all covered within a day at 6-hourly runs."""
    per_run = int(os.environ.get("FS_CUSTOM_BRAVE_PER_RUN", BRAVE_PER_RUN)) if per_run is None else per_run
    kws = [(k, "zh") for k in board["keywords_zh"]] + [(k, "en") for k in board["keywords_en"]]
    if not kws or per_run <= 0:
        return []
    n_kw = max(1, per_run // 2)
    every = float(os.environ.get("FS_CUSTOM_INTERVAL_HOURS", INTERVAL_HOURS)) or INTERVAL_HOURS
    start = (int(now.timestamp() // (every * 3600)) * n_kw) % len(kws)
    picked = [kws[(start + i) % len(kws)] for i in range(min(n_kw, len(kws)))]
    return [(k, lang, kind) for k, lang in picked for kind in ("news", "web")][:per_run]


def _brave_month_key(now: datetime) -> str:
    return f"brave:custom:{now:%Y-%m}"


def brave_used(store, now: datetime) -> int:
    if store is None:
        return 0
    row = store.conn.execute("SELECT SUM(value) FROM metric_snapshots WHERE key=? AND metric='requests'",
                             (_brave_month_key(now),)).fetchone()
    return int(row[0] or 0) if row else 0


def collect(board: dict[str, Any], store, since: datetime, client: httpx.Client | None = None,
            searchers: dict[str, Callable] | None = None, now: datetime | None = None,
            stats: dict[str, int] | None = None) -> list[RawItem]:
    client = client or make_client(None, timeout=25.0)
    now = now or datetime.now(timezone.utc)
    stats = {} if stats is None else stats
    kws_en, kws_zh = board["keywords_en"], board["keywords_zh"]
    brave_key = os.environ.get("BRAVE_API_KEY", "")
    fns = searchers or {
        "google_news": lambda q, lang: gn.google_news(client, q, since, lang, limit=15),
        "hackernews": lambda q, lang: gn.hn_search(client, q, since, limit=15) if lang == "en" else [],
        "github": lambda q, lang: gn.github_search(client, q, since, os.environ.get("GITHUB_TOKEN", ""), 10) if lang == "en" else [],
        "v2ex": lambda q, lang: gn.v2ex_search(client, q, since, 15) if lang == "zh" else [],
        "gdelt": lambda q, lang: gn.gdelt(client, f'"{q}"' if " " in q else q, since, 20) if lang == "en" else [],
        "arxiv": lambda q, lang: gn.arxiv(client, f'abs:"{q}"', since, 10) if lang == "en" else [],
        "brave": (lambda q, lang, kind: brave.search(client, brave_key, q, kind, since, lang, now=now)) if brave_key else None,
    }
    items: dict[tuple[str, str], RawItem] = {}

    def add(it: RawItem, src: str) -> None:
        if (it.source, it.external_id) not in items:
            items[(it.source, it.external_id)] = it
            stats[src] = stats.get(src, 0) + 1

    for src in board["sources"]:
        if src in ("local", "brave") or not fns.get(src):
            continue
        for lang, kws in (("en", kws_en), ("zh", kws_zh)):
            for q in kws:
                if src == "google_news" and searchers is None:
                    time.sleep(1.2)  # Google News answers 429 to bursts
                try:
                    for it in fns[src](q, lang):
                        add(it, src)
                except Exception as e:  # one dead searcher must not sink the board
                    log.warning("custom board %s: %s(%s) failed: %s", board["id"], src, q, e)
    if "brave" in board["sources"] and fns.get("brave"):
        budget = int(os.environ.get("FS_CUSTOM_BRAVE_MONTHLY", BRAVE_MONTHLY)) - brave_used(store, now)
        plan = brave_plan(board, now)[:max(0, budget)]
        if len(plan) < len(brave_plan(board, now)):
            log.warning("custom board %s: Brave monthly cap reached (%s left)", board["id"], max(0, budget))
        sent = 0
        for q, lang, kind in plan:
            if sent and searchers is None:
                time.sleep(1.1)  # Brave rate limit is per second
            sent += 1
            try:
                for it in fns["brave"](q, lang, kind):
                    add(it, "brave")
            except Exception as e:
                log.warning("custom board %s: brave %s(%s) failed: %s", board["id"], kind, q, e)
        if sent and store is not None:
            store.add_snapshot(_brave_month_key(now), "requests", float(sent), now)
        stats["brave_requests"] = sent
    if "local" in board["sources"] and store is not None:
        for it in store.items(since=since):
            if _kw_hits(f"{it.title} {it.text[:600]}", kws_en + kws_zh):
                add(it, "local")
    return list(items.values())


def score(ev: Event, board: dict[str, Any], now: datetime) -> ScoreBreakdown:
    kws = board["keywords_en"] + board["keywords_zh"]
    title_hits = {k for it in ev.items for k in _kw_hits(it.title, kws)}
    text_hits = {k for it in ev.items for k in _kw_hits(it.text or "", kws)} - title_hits
    comp: dict[str, float] = {"relevance": min(35.0, 12 * len(title_hits) + 5 * len(text_hits))}
    reasons = [f"相关度：标题命中 {'、'.join(sorted(title_hits)) or '无'}" + (f"；正文命中 {'、'.join(sorted(text_hits))}" if text_hits else "")]
    latest = max(aware(it.published_at) for it in ev.items)
    age_h = max(0.0, (now - latest).total_seconds() / 3600)
    comp["freshness"] = round(20 * max(0.0, 1 - age_h / 72), 1)
    srcs = sorted({it.source for it in ev.items})
    comp["authority"] = float(max(AUTHORITY.get(s, 8) for s in srcs))
    if len(srcs) > 1:
        comp["confirm"] = min(15.0, 6.0 * (len(srcs) - 1))
    heat = 0.0
    for it in ev.items:
        m = it.metrics or {}
        heat = max(heat, (m.get("points") or 0) / 20, (m.get("stars") or 0) / 100, (m.get("replies") or 0) / 5,
                   (m.get("likes") or 0) / 50, float(m.get("heat") or 0))
    if heat:
        comp["heat"] = round(min(15.0, heat), 1)
    reasons.append(f"信源：{'、'.join(srcs)} · {age_h:.0f} 小时前")
    total = max(0.0, min(100.0, sum(comp.values())))
    return ScoreBreakdown(components=comp, total=round(total, 1), reasons=reasons, barrier_type="其他")


def run_board(board: dict[str, Any], store, es, boards: Boards, now: datetime | None = None,
              first_run_days: float = 3, use_llm: bool = True, searchers=None, suggest: Callable | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    since = now - (timedelta(days=first_run_days) if not board.get("last_run_at") else timedelta(hours=30))
    key = board_key(board["id"])
    try:
        if use_llm:
            board = ensure_keywords(board, boards, suggest)
        stats: dict[str, int] = {}
        items = collect(board, store, since, searchers=searchers, now=now, stats=stats)
        events = cluster(items, topics=False)
        before = {r[0] for r in es.conn.execute("SELECT id FROM events WHERE board=?", (key,))}
        scored: list[tuple[Event, ScoreBreakdown]] = []
        for ev in events:
            ev.id = hashlib.sha1(f"{key}|{ev.canonical_key}".encode()).hexdigest()[:12]
            ev.board = key
            scored.append((ev, score(ev, board, now)))
        scored.sort(key=lambda p: p[1].total, reverse=True)
        # one hot topic, one card (stories.py), as on the market boards
        from .stories import Stories
        story_on = os.environ.get("FS_STORY_MERGE", "1") != "0"
        if story_on:
            Stories(store.conn).release_grown(key, events)
        members = set(Stories(store.conn).links(key)) if story_on else set()
        top_n = int(os.environ.get("FS_LLM_TRIAGE_CUSTOM", "12"))
        verdicts: dict[str, dict[str, Any]] = {}
        todo: list[Event] = []
        for ev, bd in scored:
            cached = es.get_llm(ev.id)
            if cached and cached.get("_n_items") == len(ev.items):
                verdicts[ev.id] = cached
            elif use_llm and ev.canonical_key not in members and len(todo) < top_n and bd.total >= 25:
                todo.append(ev)
        calls = len(todo)
        from . import llm
        for ev, x in zip(todo, llm.pmap(lambda e: judge(e, board), todo)):  # parallel model calls
            if x:
                x["_n_items"] = len(ev.items)
                verdicts[ev.id] = x
        for ev, bd in scored:
            x = verdicts.get(ev.id)
            if x and x.get("opportunity_score") is not None:
                rule = bd.total
                bd.total = round(0.4 * rule + 0.6 * x["opportunity_score"], 1)
                bd.components["llm"] = float(x["opportunity_score"])
                bd.reasons.insert(0, f"LLM 研判：{x['opportunity_score']} 分 — {x.get('one_liner_zh', '')}")
                if x.get("category") in CATEGORIES:
                    bd.barrier_type = x["category"]
                ev.title = x.get("headline_zh") or ev.title
        es.save_events(scored, "custom", now)  # rows must exist before verdicts can be attached
        for eid, x in verdicts.items():
            es.set_llm(eid, x)
        if story_on:
            try:
                log.info("story merge %s: %s", key, Stories(store.conn).run(now, board=key, judge=use_llm))
            except Exception as e:  # never break the run
                log.warning("story merge %s: %s: %s", key, type(e).__name__, e)
        new = sum(ev.id not in before for ev, _ in scored)
        by_src = " ".join(f"{SRC_SHORT.get(k, k)} {v}" for k, v in sorted(stats.items(), key=lambda kv: -kv[1])
                          if k != "brave_requests" and v)
        boards.mark(board["id"], f"ok · {len(items)} 条原始信息（{by_src or '无'}）· {len(scored)} 个事件 · 新增 {new} · 研判 {calls}",
                    len(scored), new)
        return len(scored)
    except Exception as e:
        log.exception("custom board %s failed", board["id"])
        boards.mark(board["id"], f"失败：{type(e).__name__}: {str(e)[:120]}")
        return 0


_running: set[int] = set()
_lock = threading.Lock()


def run_async(board_id: int, db_path: str) -> bool:
    """Fire-and-forget run in a thread with its own connection. False if already running."""
    with _lock:
        if board_id in _running:
            return False
        _running.add(board_id)

    def work():
        from .eventstore import EventStore
        from .storage import Store
        st = Store(db_path)
        try:
            acc = Accounts(st)
            bs = Boards(acc)
            b = bs.get(board_id)
            if b:
                run_board(b, st, EventStore(st), bs)
        finally:
            st.close()
            with _lock:
                _running.discard(board_id)

    threading.Thread(target=work, name=f"fs-board-{board_id}", daemon=True).start()
    return True


def is_running(board_id: int) -> bool:
    return board_id in _running


def run_due(store, es, limit: int = 10) -> int:
    every = float(os.environ.get("FS_CUSTOM_INTERVAL_HOURS", INTERVAL_HOURS))
    acc = Accounts(store)
    bs = Boards(acc)
    n = 0
    for b in bs.due(every, limit):
        if b["id"] in _running:
            continue
        run_board(b, store, es, bs)
        n += 1
    return n
