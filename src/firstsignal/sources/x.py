"""X (Twitter) API v2: recent tweets for configured user ids."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, SourceSkipped, register

API = "https://api.twitter.com/2"


@register
class XSource(Source):
    name = "x"
    layer = "primary"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None, store=None):
        cfg = config or {}
        self.user_ids: list[str] = [str(u) for u in cfg.get("user_ids", [])]
        self.handles: dict[str, str] = {str(k): v for k, v in (cfg.get("handles") or {}).items()}
        # Curated watchlist kept outside the repo (closed asset): one "<numeric id>  # @handle" per line.
        wl = cfg.get("user_ids_file") or os.environ.get("FS_X_WATCHLIST")
        if wl and os.path.exists(wl):
            with open(wl, encoding="utf-8") as fh:
                for line in fh:
                    uid, _, note = line.partition("#")
                    uid = uid.strip()
                    if uid.isdigit() and uid not in self.user_ids:
                        self.user_ids.append(uid)
                    m = re.search(r"@(\w+)", note)
                    if uid.isdigit() and m:
                        self.handles[uid] = m.group(1)
        self.max_results: int = int(cfg.get("max_results", 100))
        # X bills per post read: skip retweets/replies by default and only fetch posts newer than the last run.
        self.exclude: list[str] = cfg.get("exclude", ["retweets", "replies"])
        self.token = token if token is not None else os.environ.get("X_BEARER_TOKEN")
        self._client = client
        self.store = store
        # Keyword searches (recent search API, billed per post read): [{"q": ..., "every_hours": 3, "max_results": 20}]
        self.searches: list[dict[str, Any]] = [q if isinstance(q, dict) else {"q": q} for q in cfg.get("searches", [])]

    def _last_fetch(self) -> datetime | None:
        if self.store is None:
            return None
        row = self.store.conn.execute(
            "SELECT value FROM metric_snapshots WHERE key='x:last_fetch' AND metric='ts' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        return datetime.fromtimestamp(row[0], tz=timezone.utc) if row else None

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.token:
            raise SourceSkipped("x: X_BEARER_TOKEN not set")
        if not self.user_ids and not self.searches:
            raise SourceSkipped("x: no user_ids or searches configured")
        client = make_client(self._client)
        now = datetime.now(timezone.utc)
        found = self._search(client, now)
        last = self._last_fetch()
        if last is not None and last > aware(since):
            since = last - timedelta(minutes=5)  # small overlap; X dedups re-reads within the UTC day
        start = aware(since).strftime("%Y-%m-%dT%H:%M:%SZ")
        headers = {"Authorization": f"Bearer {self.token}"}
        items: list[RawItem] = []
        for uid in self.user_ids:
            resp = client.get(
                f"{API}/users/{uid}/tweets",
                params={
                    "start_time": start,
                    "max_results": max(5, min(self.max_results, 100)),
                    "tweet.fields": "created_at,public_metrics,entities,author_id",
                    **({"exclude": ",".join(self.exclude)} if self.exclude else {}),
                },
                headers=headers,
            )
            resp.raise_for_status()
            body = resp.json()
            users = {u["id"]: u.get("username") for u in body.get("includes", {}).get("users", [])}
            if uid in self.handles:
                users.setdefault(uid, self.handles[uid])
            for t in body.get("data", []) or []:
                items.append(self._to_item(t, users))
        if self.store is not None:
            self.store.add_snapshot("x:last_fetch", "ts", now.timestamp(), now)
        seen = {i.external_id for i in items}
        return items + [i for i in found if i.external_id not in seen]

    def _search(self, client: httpx.Client, now: datetime) -> list[RawItem]:
        """Run due keyword searches incrementally (start_time = last run of that query)."""
        out: list[RawItem] = []
        headers = {"Authorization": f"Bearer {self.token}"}
        for s in self.searches:
            q = s["q"]
            key = "x:search:" + hashlib.sha1(q.encode()).hexdigest()[:10]
            last = None
            if self.store is not None:
                row = self.store.conn.execute(
                    "SELECT MAX(value) FROM metric_snapshots WHERE key=? AND metric='ts'", (key,)).fetchone()
                last = datetime.fromtimestamp(row[0], tz=timezone.utc) if row and row[0] else None
            every = float(s.get("every_hours", 3))
            if last is not None and (now - last).total_seconds() < every * 3600 - 300:
                continue
            start = max(last or now - timedelta(hours=every), now - timedelta(days=6, hours=23))
            resp = client.get(f"{API}/tweets/search/recent", headers=headers, params={
                "query": q, "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "max_results": max(10, min(int(s.get("max_results", 20)), 100)),
                "tweet.fields": "created_at,public_metrics,entities,author_id,lang"})
            resp.raise_for_status()
            for t in resp.json().get("data", []) or []:
                it = self._to_item(t, {})
                it.metrics["search"] = s.get("name") or q[:40]
                out.append(it)
            if self.store is not None:
                self.store.add_snapshot(key, "ts", now.timestamp(), now)
        return out

    def _to_item(self, t: dict, users: dict[str, str]) -> RawItem:
        username = users.get(t.get("author_id", ""), None)
        handle = username or "i"
        urls = (t.get("entities") or {}).get("urls") or []
        linked = next((u.get("expanded_url") for u in urls if u.get("expanded_url")), None)
        pm = t.get("public_metrics") or {}
        text = t.get("text", "")
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=str(t["id"]),
            url=f"https://x.com/{handle}/status/{t['id']}",
            title=text.splitlines()[0][:140] if text else "",
            text=text,
            author=username,
            published_at=parse_iso(t["created_at"]),
            metrics={
                "likes": int(pm.get("like_count") or 0),
                "retweets": int(pm.get("retweet_count") or 0),
                "replies": int(pm.get("reply_count") or 0),
                "linked_url": linked,
            },
        )
