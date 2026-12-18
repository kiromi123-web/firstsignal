"""博主跟踪: users follow specific accounts on X, Truth Social, Telegram (public channels) and YouTube.

Accounts are shared: if 50 users follow @realDonaldTrump we fetch it once and analyse each post once
(posts + AI analysis live on the account, users only hold a subscription row). That keeps X spend and
LLM spend proportional to *distinct* accounts, not to users.

  platform   resolve                                        fetch (incremental)                         cost
  x          GET /2/users/by/username/<h>   ($0.010)        /2/users/<id>/tweets since_id               $0.005/post, daily cap
  truth      /api/v1/accounts/lookup?acct=<h> (Mastodon)    /api/v1/accounts/<id>/statuses since_id     free
  telegram   t.me/s/<h> (public channels only)              same page, posts newer than last id         free
  youtube    youtube.com/@h → canonical /channel/UC…        feeds/videos.xml?channel_id=UC…             free

Telegram groups and private channels have no web preview — they cannot be read without joining with a
user account, which we don't do. Analysis = cheap model (DeepSeek via OpenRouter), batched per account.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .accounts import Accounts, AuthError, _iso
from .redact import redact
from .sources._http import parse_iso

log = logging.getLogger("firstsignal.follows")

PLATFORMS = {
    "x": {"label": "X", "every_min": 30},
    "truth": {"label": "Truth Social", "every_min": 10},
    "telegram": {"label": "Telegram", "every_min": 15},
    "youtube": {"label": "YouTube", "every_min": 60},
}
DEFAULT_LIMITS = {"free": (5, 0), "pro": (30, 10), "team": (100, 30), "admin": (500, 500)}  # (total, of which X)
CATEGORIES = ["政策", "经济贸易", "市场", "科技产品", "公司", "人事", "地缘", "观点", "日常", "广告"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
X_API = "https://api.twitter.com/2"
ATOM = "{http://www.w3.org/2005/Atom}"
MEDIA = "{http://search.yahoo.com/mrss/}"
YT = "{http://www.youtube.com/xml/schemas/2015}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS follow_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL, handle TEXT NOT NULL, platform_id TEXT,
    display_name TEXT, avatar TEXT, url TEXT, followers INTEGER, bio TEXT,
    cursor TEXT, last_fetch_at TEXT, last_status TEXT, last_post_at TEXT, created_at TEXT NOT NULL,
    UNIQUE(platform, handle)
);
CREATE TABLE IF NOT EXISTS user_follows (
    user_id INTEGER NOT NULL, account_id INTEGER NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, account_id)
);
CREATE INDEX IF NOT EXISTS idx_user_follows_acc ON user_follows(account_id);
CREATE TABLE IF NOT EXISTS follow_posts (
    account_id INTEGER NOT NULL, post_id TEXT NOT NULL, url TEXT, text TEXT, kind TEXT,
    published_at TEXT NOT NULL, metrics_json TEXT, media_json TEXT, analysis_json TEXT, fetched_at TEXT NOT NULL,
    PRIMARY KEY (account_id, post_id)
);
CREATE INDEX IF NOT EXISTS idx_follow_posts_time ON follow_posts(account_id, published_at);
"""


class FollowError(AuthError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _client(client: httpx.Client | None = None) -> httpx.Client:
    return client or httpx.Client(timeout=20, follow_redirects=False,
                                  headers={"User-Agent": UA, "Accept-Language": "en,zh-CN;q=0.8"})


def _text(h: str | None) -> str:
    h = re.sub(r"<br\s*/?>|</p>\s*<p[^>]*>", "\n", h or "")
    return html.unescape(re.sub(r"<[^>]+>", "", h)).strip()


# ───────────── input parsing ─────────────

_HANDLE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def parse_target(raw: str, platform: str | None = None) -> tuple[str, str]:
    """URL or @handle (+ optional platform) → (platform, handle). handle keeps YouTube 'UC…' ids as-is."""
    s = (raw or "").strip()
    if not s:
        raise FollowError("请输入主页链接或用户名")
    s = re.sub(r"[?#].*$", "", s).rstrip("/")
    m = re.match(r"^(?:https?://)?(?:www\.|mobile\.)?(x\.com|twitter\.com|truthsocial\.com|t\.me|telegram\.me|"
                 r"(?:m\.)?youtube\.com|youtu\.be)/(.+)$", s, re.I)
    if m:
        host, path = m.group(1).lower(), m.group(2)
        parts = [p for p in path.split("/") if p]
        if host in ("x.com", "twitter.com"):
            platform, h = "x", parts[0]
        elif host == "truthsocial.com":
            platform, h = "truth", parts[0]
        elif host in ("t.me", "telegram.me"):
            if parts[0] in ("joinchat",) or parts[0].startswith("+"):
                raise FollowError("这是私密群组/频道的邀请链接，网页读不到内容，只支持公开频道")
            h = parts[1] if parts[0] == "s" and len(parts) > 1 else parts[0]
            platform = "telegram"
        elif host == "youtu.be":
            raise FollowError("这是单个视频链接，请贴频道主页（youtube.com/@xxx）")
        else:
            platform = "youtube"
            if parts[0] == "channel" and len(parts) > 1:
                h = parts[1]
            elif parts[0] in ("c", "user") and len(parts) > 1:
                h = "@" + parts[1]
            elif parts[0].startswith("@"):
                h = parts[0]
            else:
                raise FollowError("没认出这个 YouTube 链接，请贴频道主页（youtube.com/@xxx）")
    else:
        if not platform:
            raise FollowError("只填用户名时请选择平台，或直接粘贴主页链接")
        h = s
    if platform not in PLATFORMS:
        raise FollowError("暂不支持这个平台")
    h = h.lstrip("@") if platform != "youtube" else h
    if platform == "youtube" and not h.startswith(("@", "UC")):
        h = "@" + h
    if not _HANDLE.match(h.lstrip("@")):
        raise FollowError("用户名格式不对")
    if platform in ("x", "truth", "telegram") and h.lower() in ("home", "explore", "search", "i", "s", "share", "settings"):
        raise FollowError("这不是一个用户主页链接")
    return platform, (h if platform == "youtube" and h.startswith("UC") else h.lower())


# ───────────── resolvers (profile) ─────────────

def _x_headers() -> dict[str, str]:
    tok = os.environ.get("X_BEARER_TOKEN")
    if not tok:
        raise FollowError("服务器没有配置 X 接口，暂时不能跟踪 X 账号", 503)
    return {"Authorization": f"Bearer {tok}"}


def resolve(platform: str, handle: str, client: httpx.Client | None = None) -> dict[str, Any]:
    c = _client(client)
    if platform == "x":
        r = c.get(f"{X_API}/users/by/username/{handle}", headers=_x_headers(),
                  params={"user.fields": "name,profile_image_url,public_metrics,description"})
        d = (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}) or {}
        if r.status_code != 200 or "data" not in d:
            raise FollowError(f"X 上找不到 @{handle}" if r.status_code in (200, 404) else f"X 接口错误 {r.status_code}")
        u = d["data"]
        return {"platform_id": u["id"], "display_name": u.get("name"), "avatar": u.get("profile_image_url"),
                "followers": (u.get("public_metrics") or {}).get("followers_count"), "bio": u.get("description"),
                "url": f"https://x.com/{handle}"}
    if platform == "truth":
        r = c.get("https://truthsocial.com/api/v1/accounts/lookup", params={"acct": handle})
        if r.status_code != 200:
            raise FollowError(f"Truth Social 上找不到 @{handle}" if r.status_code == 404 else f"Truth Social 返回 {r.status_code}")
        u = r.json()
        return {"platform_id": u["id"], "display_name": u.get("display_name") or u.get("username"),
                "avatar": u.get("avatar_static") or u.get("avatar"), "followers": u.get("followers_count"),
                "bio": _text(u.get("note"))[:300], "url": f"https://truthsocial.com/@{u.get('username', handle)}"}
    if platform == "telegram":
        r = c.get(f"https://t.me/s/{handle}")
        if r.status_code in (301, 302) or "tgme_channel_info" not in r.text:
            raise FollowError("这不是公开频道（群组和私密频道没有网页预览，读不到内容）")
        og = lambda p: (re.search(rf'<meta property="og:{p}" content="([^"]*)"', r.text) or [None, None])[1]
        subs = re.search(r'counter_value">([^<]+)</span> <span class="counter_type">(?:subscribers|订阅者)', r.text)
        return {"platform_id": handle, "display_name": html.unescape(og("title") or handle), "avatar": og("image"),
                "followers": int(_num(subs.group(1))) if subs else None, "bio": html.unescape(og("description") or "")[:300],
                "url": f"https://t.me/{handle}"}
    if platform == "youtube":
        if handle.startswith("UC"):
            cid, page = handle, None
        else:
            r = c.get(f"https://www.youtube.com/{handle}")
            m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{20,})"', r.text)
            if r.status_code != 200 or not m:
                raise FollowError(f"YouTube 上找不到 {handle}")
            cid, page = m.group(1), r.text
        feed = c.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": cid})
        if feed.status_code != 200:
            raise FollowError("这个 YouTube 频道没有公开视频列表")
        root = ET.fromstring(feed.content)
        og = (lambda p: (re.search(rf'<meta property="og:{p}" content="([^"]*)"', page) or [None, None])[1]) if page else (lambda p: None)
        return {"platform_id": cid, "display_name": html.unescape(og("title") or root.findtext(f"{ATOM}title") or handle),
                "avatar": og("image"), "followers": None, "bio": html.unescape(og("description") or "")[:300],
                "url": f"https://www.youtube.com/channel/{cid}"}
    raise FollowError("暂不支持这个平台")


def _num(s: str) -> float:
    s = s.strip().upper().replace(",", "")
    mul = {"K": 1e3, "M": 1e6, "B": 1e9}.get(s[-1:], 1)
    try:
        return float(s.rstrip("KMB")) * mul
    except ValueError:
        return 0.0


# ───────────── fetchers (new posts since cursor) ─────────────

def _post(pid: str, url: str, text: str, ts: datetime, kind: str = "post", metrics: dict | None = None,
          media: list | None = None) -> dict[str, Any]:
    return {"post_id": str(pid), "url": url, "text": text.strip()[:4000], "kind": kind, "published_at": ts,
            "metrics": {k: v for k, v in (metrics or {}).items() if v is not None}, "media": media or []}


def fetch_posts(acc: dict[str, Any], client: httpx.Client | None = None, x_budget: int = 0) -> tuple[list[dict], str | None]:
    """Return (posts newest-first, new cursor). First fetch returns at most a handful of recent posts."""
    c, p, cur = _client(client), acc["platform"], acc.get("cursor")
    if p == "x":
        if x_budget <= 0:
            raise FollowError("今日 X 读取额度已用完，明天继续", 429)
        params = {"max_results": 10 if not cur else min(100, max(5, x_budget)), "exclude": "replies,retweets",
                  "tweet.fields": "created_at,public_metrics,entities,attachments"}
        if cur:
            params["since_id"] = cur
        r = c.get(f"{X_API}/users/{acc['platform_id']}/tweets", headers=_x_headers(), params=params)
        if r.status_code == 429:
            raise FollowError("X 接口限流，稍后重试", 429)
        r.raise_for_status()
        out = []
        for t in r.json().get("data") or []:
            pm = t.get("public_metrics") or {}
            out.append(_post(t["id"], f"https://x.com/{acc['handle']}/status/{t['id']}", t.get("text") or "",
                             parse_iso(t["created_at"]), "post",
                             {"likes": pm.get("like_count"), "reposts": pm.get("retweet_count"),
                              "replies": pm.get("reply_count"), "views": pm.get("impression_count")},
                             [{"type": "media"}] if (t.get("attachments") or {}).get("media_keys") else []))
        return out, (out[0]["post_id"] if out else cur)
    if p == "truth":
        params = {"limit": 20 if cur else 8, "exclude_replies": "true"}
        if cur:
            params["since_id"] = cur
        r = c.get(f"https://truthsocial.com/api/v1/accounts/{acc['platform_id']}/statuses", params=params)
        r.raise_for_status()
        out = []
        for s in r.json():
            src, kind = s, "post"
            if s.get("reblog"):
                src, kind = s["reblog"], "repost"
            text = _text(src.get("content"))
            card = src.get("card") or {}
            if card.get("title") and card.get("title") not in text:
                text = f"{text}\n[链接] {card['title']}".strip()
            media = [{"type": m.get("type"), "url": m.get("preview_url") or m.get("url")} for m in src.get("media_attachments") or []]
            if not text and media:
                text = f"[仅{'视频' if any(m['type'] == 'video' for m in media) else '图片'}]"
            out.append(_post(s["id"], s.get("url") or f"https://truthsocial.com/@{acc['handle']}/{s['id']}", text,
                             parse_iso(s["created_at"]), kind,
                             {"likes": s.get("favourites_count"), "reposts": s.get("reblogs_count"),
                              "replies": s.get("replies_count")}, media))
        out.sort(key=lambda x: -int(x["post_id"]) if x["post_id"].isdigit() else 0)
        if not cur:
            out = out[:8]  # the API ignores small limits; first follow shows only the latest few
        return out, (out[0]["post_id"] if out else cur)
    if p == "telegram":
        from .sources.global_news import _TG_AD, _TG_MSG, _TG_TEXT, _TG_TIME, _TG_VIEWS, _tg_views
        r = c.get(f"https://t.me/s/{acc['handle']}")
        r.raise_for_status()
        last = int(cur or 0)
        out = []
        for post, body in _TG_MSG.findall(r.text):
            n = int(post.rsplit("/", 1)[-1]) if post.rsplit("/", 1)[-1].isdigit() else 0
            tm = _TG_TIME.search(body)
            if n <= last or not tm:
                continue
            tx = _TG_TEXT.search(body)
            text = _text(tx.group(1)) if tx else ""
            if not text:
                text = "[仅图片/视频]" if "tgme_widget_message_photo" in body or "video" in body else ""
            if not text or _TG_AD.search(text):
                continue  # empty or sponsored
            vw = _TG_VIEWS.search(body)
            out.append(_post(str(n), f"https://t.me/{post}", text, parse_iso(tm.group(1)), "post",
                             {"views": _tg_views(vw.group(1)) if vw else None}))
        out.sort(key=lambda x: -int(x["post_id"]))
        if not cur:
            out = out[:8]
        return out, (out[0]["post_id"] if out else cur)
    if p == "youtube":
        r = c.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": acc["platform_id"]})
        r.raise_for_status()
        root = ET.fromstring(r.content)
        since = parse_iso(cur) if cur else _now() - timedelta(days=14)
        out = []
        for e in root.iter(f"{ATOM}entry"):
            ts = parse_iso((e.findtext(f"{ATOM}published") or "").strip())
            if ts <= since:
                continue
            vid = e.findtext(f"{YT}videoId") or e.findtext(f"{ATOM}id") or ""
            stats = e.find(f"{MEDIA}group/{MEDIA}community/{MEDIA}statistics")
            title = (e.findtext(f"{ATOM}title") or "").strip()
            desc = e.findtext(f"{MEDIA}group/{MEDIA}description") or ""
            out.append(_post(vid, f"https://www.youtube.com/watch?v={vid}", f"{title}\n{desc[:1500]}", ts, "video",
                             {"views": int(stats.get("views")) if stats is not None else None},
                             [{"type": "video", "url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"}]))
        out.sort(key=lambda x: x["published_at"], reverse=True)
        if not cur:
            out = out[:5]
        return out, (out[0]["published_at"].isoformat() if out else cur)
    raise FollowError("暂不支持这个平台")


# ───────────── analysis ─────────────

ANALYSE_SYSTEM = (
    "你是社交媒体情报分析员，服务中文读者。下面是某个账号最新发布的若干条帖子/视频。逐条分析，用大白话中文输出。\n"
    "每条给：summary_zh（≤90 字，把原文意思完整翻译/概括成中文，引用的数字、日期、人名、公司名保留）、"
    "importance（0–100：对政策、市场、行业、公司有实质影响的新信息 ≥70；表态/观点 40–60；日常、转发、广告、纯图片 ≤25）、"
    "category（从 [{cats}] 中选一个）、why_zh（≤60 字，为什么值得注意、可能影响谁；日常类留空）、"
    "affected（受影响的对象数组，每个 {{\"name\": 中文名, \"type\": 公司/行业/国家/商品/货币/股票, \"ticker\": 有就写如 NVDA、00700，没有留空}}，最多 4 个）。\n"
    "只陈述事实与可能的影响方向，不给买入卖出、目标价、仓位等投资建议，不编造原文没有的信息。\n"
    "只输出 JSON：{{\"items\": [{{\"id\": 原样返回, \"summary_zh\": \"\", \"importance\": 0, \"category\": \"\", \"why_zh\": \"\", \"affected\": []}}]}}"
)
_ADVICE = re.compile(r"建议(买入|卖出|持有|加仓|减仓|做多|做空)|目标价|止损|抄底|梭哈")


def analyse(acc: dict[str, Any], posts: list[dict[str, Any]], llm_fn=None) -> dict[str, dict[str, Any]]:
    """Batch-analyse posts of one account → {post_id: analysis}. Failures return {} (retried next round)."""
    if not posts:
        return {}
    from . import custom_boards as cb
    llm_fn = llm_fn or (lambda s, u: cb._cheap_llm(s, u, 2400))
    who = f"{acc.get('display_name') or acc['handle']}（{PLATFORMS[acc['platform']]['label']} @{acc['handle']}）"
    if acc.get("bio"):
        who += f"，简介：{acc['bio'][:160]}"
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(posts), 10):
        chunk = posts[i:i + 10]
        body = "\n\n".join(f"[id={p['post_id']}] {p['published_at'].strftime('%Y-%m-%d %H:%M')} UTC"
                           f"{' 转发' if p['kind'] == 'repost' else ''}{' 视频' if p['kind'] == 'video' else ''}\n{p['text'][:1500]}"
                           for p in chunk)
        try:
            from .markets import loads_lenient
            d = loads_lenient(llm_fn(ANALYSE_SYSTEM.format(cats="/".join(CATEGORIES)), f"账号：{who}\n\n{body}")) or {}
        except Exception as e:  # noqa: BLE001
            log.warning("follow analyse %s failed: %s", acc["handle"], e)
            continue
        for x in d.get("items") or []:
            pid = str(x.get("id", "")).strip()
            if not pid:
                continue
            try:
                imp = max(0, min(100, int(float(x.get("importance")))))
            except (TypeError, ValueError):
                imp = None
            aff = [a for a in (x.get("affected") or []) if isinstance(a, dict) and a.get("name")][:4]
            out[pid] = {"summary_zh": _ADVICE.sub("", str(x.get("summary_zh") or ""))[:240],
                        "why_zh": _ADVICE.sub("", str(x.get("why_zh") or ""))[:200],
                        "importance": imp, "category": x.get("category") if x.get("category") in CATEGORIES else "观点",
                        "affected": [{k: str(a.get(k) or "")[:30] for k in ("name", "type", "ticker")} for a in aff]}
    return out


# ───────────── store ─────────────

class Follows:
    def __init__(self, store):
        self.store = store
        self.acc = Accounts(store)
        self.conn = self.acc.conn
        self.conn.executescript(SCHEMA)

    # limits
    def limits(self, user: dict[str, Any] | None) -> dict[str, int]:
        ent = self.acc.entitlements(user)
        total, x = DEFAULT_LIMITS.get(ent["plan"], DEFAULT_LIMITS["free"])
        return {"follows": int(ent.get("follows", total)), "follows_x": int(ent.get("follows_x", x))}

    def _row(self, r) -> dict[str, Any]:
        d = dict(r)
        d["platform_label"] = PLATFORMS.get(d["platform"], {}).get("label", d["platform"])
        return d

    def account(self, aid: int) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM follow_accounts WHERE id=?", (aid,)).fetchone()
        return self._row(r) if r else None

    def list(self, user: dict[str, Any] | None) -> list[dict[str, Any]]:
        uid = user["id"] if user else 0
        rows = self.conn.execute(
            """SELECT a.*, uf.created_at AS followed_at,
                      (SELECT COUNT(*) FROM follow_posts p WHERE p.account_id=a.id) AS posts,
                      (SELECT COUNT(*) FROM user_follows u2 WHERE u2.account_id=a.id) AS subscribers
               FROM user_follows uf JOIN follow_accounts a ON a.id=uf.account_id WHERE uf.user_id=? ORDER BY uf.created_at""",
            (uid,))
        return [self._row(r) for r in rows]

    def add(self, user: dict[str, Any] | None, target: str, platform: str | None = None,
            client: httpx.Client | None = None) -> dict[str, Any]:
        platform, handle = parse_target(target, platform or None)
        uid = user["id"] if user else 0
        lim = self.limits(user)
        mine = self.list(user)
        if any(a["platform"] == platform and a["handle"] == handle for a in mine):
            raise FollowError("你已经在跟踪这个账号了")
        if len(mine) >= lim["follows"]:
            raise FollowError(f"当前套餐最多跟踪 {lim['follows']} 个账号，升级套餐可以跟踪更多", 403)
        if platform == "x" and sum(a["platform"] == "x" for a in mine) >= lim["follows_x"]:
            raise FollowError("当前套餐不含 X 账号跟踪" if lim["follows_x"] == 0
                              else f"当前套餐最多跟踪 {lim['follows_x']} 个 X 账号", 403)
        row = self.conn.execute("SELECT * FROM follow_accounts WHERE platform=? AND handle=?", (platform, handle)).fetchone()
        if row is None:
            info = resolve(platform, handle, client)
            with self.conn:
                cur = self.conn.execute(
                    """INSERT INTO follow_accounts (platform, handle, platform_id, display_name, avatar, url, followers, bio, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (platform, handle, str(info["platform_id"]), info.get("display_name"), info.get("avatar"), info.get("url"),
                     info.get("followers"), info.get("bio"), _iso()))
            aid = cur.lastrowid
        else:
            aid = row["id"]
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO user_follows (user_id, account_id, created_at) VALUES (?,?,?)", (uid, aid, _iso()))
        return self.account(aid)

    def remove(self, user: dict[str, Any] | None, aid: int) -> None:
        uid = user["id"] if user else 0
        with self.conn:
            self.conn.execute("DELETE FROM user_follows WHERE user_id=? AND account_id=?", (uid, aid))
            left = self.conn.execute("SELECT COUNT(*) FROM user_follows WHERE account_id=?", (aid,)).fetchone()[0]
            if not left:  # nobody follows it any more: drop the shared account and its posts
                self.conn.execute("DELETE FROM follow_posts WHERE account_id=?", (aid,))
                self.conn.execute("DELETE FROM follow_accounts WHERE id=?", (aid,))

    def follows(self, user: dict[str, Any] | None, aid: int) -> bool:
        uid = user["id"] if user else 0
        return bool(self.conn.execute("SELECT 1 FROM user_follows WHERE user_id=? AND account_id=?", (uid, aid)).fetchone())

    def posts(self, user: dict[str, Any] | None, account_id: int | None = None, min_importance: int = 0,
              limit: int = 60, before: str | None = None) -> list[dict[str, Any]]:
        uid = user["id"] if user else 0
        q = """SELECT p.*, a.platform, a.handle, a.display_name, a.avatar FROM follow_posts p
               JOIN follow_accounts a ON a.id=p.account_id
               JOIN user_follows uf ON uf.account_id=p.account_id AND uf.user_id=?
               WHERE 1=1"""
        args: list[Any] = [uid]
        if account_id:
            q += " AND p.account_id=?"
            args.append(account_id)
        if before:
            q += " AND p.published_at < ?"
            args.append(before)
        q += " ORDER BY p.published_at DESC LIMIT ?"
        args.append(max(1, min(200, limit)) * (3 if min_importance else 1))
        out = []
        for r in self.conn.execute(q, args):
            d = dict(r)
            d["metrics"] = json.loads(d.pop("metrics_json") or "{}")
            d["media"] = json.loads(d.pop("media_json") or "[]")
            d["analysis"] = json.loads(d.pop("analysis_json") or "null")
            if min_importance and (d["analysis"] or {}).get("importance", 0) < min_importance:
                continue
            d["platform_label"] = PLATFORMS.get(d["platform"], {}).get("label")
            out.append(d)
        return out[:limit]

    # fetching
    def due(self, now: datetime | None = None, limit: int = 30) -> list[dict[str, Any]]:
        now = now or _now()
        out = []
        for r in self.conn.execute("""SELECT a.* FROM follow_accounts a WHERE EXISTS
                                      (SELECT 1 FROM user_follows u WHERE u.account_id=a.id) ORDER BY COALESCE(a.last_fetch_at,'')"""):
            every = int(os.environ.get(f"FS_FOLLOW_{r['platform'].upper()}_MIN", PLATFORMS[r["platform"]]["every_min"]))
            if not r["last_fetch_at"] or (now - datetime.fromisoformat(r["last_fetch_at"])).total_seconds() >= every * 60 - 30:
                out.append(self._row(r))
            if len(out) >= limit:
                break
        return out

    def x_budget_left(self, now: datetime | None = None) -> int:
        day = (now or _now()).strftime("%Y-%m-%d")
        cap = int(os.environ.get("FS_FOLLOW_X_DAILY", "300"))
        row = self.conn.execute("SELECT SUM(value) FROM metric_snapshots WHERE key=? AND metric='x_posts'",
                                (f"follow:x:{day}",)).fetchone()
        return max(0, cap - int(row[0] or 0))

    def refresh(self, acc: dict[str, Any], client: httpx.Client | None = None, llm_fn=None) -> int:
        now = _now()
        try:
            posts, cursor = fetch_posts(acc, client, self.x_budget_left(now) if acc["platform"] == "x" else 0)
        except (FollowError, httpx.HTTPError, ET.ParseError, ValueError, KeyError) as e:
            msg = str(e) if isinstance(e, FollowError) else f"{type(e).__name__}: {str(e)[:100]}"
            with self.conn:
                self.conn.execute("UPDATE follow_accounts SET last_fetch_at=?, last_status=? WHERE id=?", (_iso(now), redact(f"失败：{msg}")[:200], acc["id"]))
            return 0
        if acc["platform"] == "x" and posts:
            self.store.add_snapshot(f"follow:x:{now.strftime('%Y-%m-%d')}", "x_posts", len(posts), now)
        known = {r[0] for r in self.conn.execute("SELECT post_id FROM follow_posts WHERE account_id=?", (acc["id"],))}
        new = [p for p in posts if p["post_id"] not in known]
        analysis = analyse(acc, new, llm_fn) if new else {}
        with self.conn:
            for p in new:
                self.conn.execute(
                    """INSERT OR IGNORE INTO follow_posts (account_id, post_id, url, text, kind, published_at, metrics_json,
                       media_json, analysis_json, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (acc["id"], p["post_id"], p["url"], p["text"], p["kind"], _iso(p["published_at"]),
                     json.dumps(p["metrics"]), json.dumps(p["media"]),
                     json.dumps(analysis[p["post_id"]], ensure_ascii=False) if p["post_id"] in analysis else None, _iso(now)))
            last_post = max((p["published_at"] for p in posts), default=None)
            self.conn.execute(
                """UPDATE follow_accounts SET cursor=?, last_fetch_at=?, last_status=?,
                   last_post_at=COALESCE(?, last_post_at) WHERE id=?""",
                (cursor, _iso(now), f"ok · 新增 {len(new)} 条", _iso(last_post) if last_post else None, acc["id"]))
        self._retry_analysis(acc, llm_fn)
        return len(new)

    def _retry_analysis(self, acc: dict[str, Any], llm_fn=None) -> None:
        """Posts whose analysis failed earlier get another try (max 10 per round)."""
        rows = self.conn.execute("""SELECT post_id, text, kind, published_at FROM follow_posts WHERE account_id=? AND analysis_json IS NULL
                                    ORDER BY published_at DESC LIMIT 10""", (acc["id"],)).fetchall()
        if not rows:
            return
        posts = [{"post_id": r[0], "text": r[1], "kind": r[2], "published_at": datetime.fromisoformat(r[3])} for r in rows]
        res = analyse(acc, posts, llm_fn)
        with self.conn:
            for pid, x in res.items():
                self.conn.execute("UPDATE follow_posts SET analysis_json=? WHERE account_id=? AND post_id=?",
                                  (json.dumps(x, ensure_ascii=False), acc["id"], pid))


def chat_context(posts: list[dict[str, Any]], who: str = "") -> tuple[str, str]:
    """(label, text) for 问问 AI on the follow page: newest posts with their analysis."""
    if not posts:
        return "", ""
    lines = []
    for p in posts:
        x = p.get("analysis") or {}
        aff = "、".join(a["name"] + (f"({a['ticker']})" if a.get("ticker") else "") for a in x.get("affected") or [])
        lines.append(f"- [{p['published_at'][:16].replace('T', ' ')} UTC] {p.get('display_name') or p['handle']}"
                     f"（{p.get('platform_label')}）{'转发 ' if p['kind'] == 'repost' else ''}"
                     f"重要度 {x.get('importance', '?')} · {x.get('category', '')}\n  中文：{x.get('summary_zh') or ''}"
                     f"{f'｜影响：{aff}' if aff else ''}\n  原文：{p['text'][:400]}\n  {p['url']}")
    label = f"{who or '我跟踪的账号'}最新 {len(posts)} 条"
    return label, (f"用户正在查看「博主跟踪」页面，{who or '他跟踪的账号'}最新 {len(posts)} 条帖子（新→旧）：\n" + "\n".join(lines))[:14000]


# ───────────── background loop ─────────────

_running: set[int] = set()
_lock = threading.Lock()


def refresh_async(account_id: int, db_path: str) -> bool:
    with _lock:
        if account_id in _running:
            return False
        _running.add(account_id)

    def work():
        from .storage import Store
        st = Store(db_path)
        try:
            f = Follows(st)
            a = f.account(account_id)
            if a:
                f.refresh(a)
        except Exception:  # noqa: BLE001
            log.exception("follow refresh %s failed", account_id)
        finally:
            st.close()
            with _lock:
                _running.discard(account_id)

    threading.Thread(target=work, name=f"fs-follow-{account_id}", daemon=True).start()
    return True


def run_due(db_path: str, limit: int = 30) -> int:
    from .storage import Store
    st = Store(db_path)
    n = 0
    try:
        f = Follows(st)
        for a in f.due(limit=limit):
            with _lock:
                if a["id"] in _running:
                    continue
                _running.add(a["id"])
            try:
                n += f.refresh(a)
            finally:
                with _lock:
                    _running.discard(a["id"])
            time.sleep(1.0)  # be polite to t.me / truthsocial
    finally:
        st.close()
    return n


def start_loop(db_path: str, stop: threading.Event, every_s: float = 120) -> threading.Thread:
    def loop():
        while not stop.wait(every_s):
            try:
                run_due(db_path)
            except Exception:  # noqa: BLE001
                log.exception("follow loop failed")
    t = threading.Thread(target=loop, name="fs-follows", daemon=True)
    t.start()
    return t
