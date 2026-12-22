"""Local single-user access for the open-source edition.

The hosted edition has a real account system (users, sessions, plans, invites, admin console). It is not
part of this repository. Here there is exactly one user: whoever can reach the server is the local
operator and may do everything — every board, every chat model, no quotas, no sign-up, no login.

Protect a server you expose to the internet with FS_AUTH_USER / FS_AUTH_PASS (HTTP basic auth, see
web/auth.py) or your own reverse proxy. The chat panel also needs FS_CHAT_TOKEN.

Other modules only use the small interface below: `Accounts(store)` with `users_mode()`,
`bootstrap_admin()`, `session_user()`, `entitlements()`, `allowed_boards()`, `chat_used()`,
`chat_consume()`, plus `AuthError`, `RateGate`, `public_user` and `_iso`. A request's user is always
`None`, which every caller already treats as "the single local user".
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

from .storage import Store

# `user_boards` holds the custom boards (自建板块, see custom_boards.py). `users` exists only because
# custom_boards.Boards.list joins it for an owner column; the open edition never writes to it.
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT
);
CREATE TABLE IF NOT EXISTS user_boards (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, description TEXT,
    keywords_en TEXT NOT NULL DEFAULT '[]', keywords_zh TEXT NOT NULL DEFAULT '[]',
    sources TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, last_run_at TEXT, last_status TEXT, last_count INTEGER,
    pinned INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_user_boards_user ON user_boards(user_id);
"""

BUILTIN_BOARDS = ("tech", "cn", "stocks", "crypto")
# What the single local user may do. Large numbers instead of "unlimited" keep the callers' arithmetic simple.
LOCAL_ENTITLEMENTS: dict[str, Any] = {
    "plan": "local", "label": "本地", "boards": list(BUILTIN_BOARDS), "chat_daily": 100000,
    "custom_boards": 100, "follows": 500, "follows_x": 500, "models": "*",
}


def _iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


class AuthError(Exception):
    """A request the caller should answer with `status` (custom boards and follows raise it too)."""

    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


class Accounts:
    def __init__(self, store: Store | sqlite3.Connection):
        self.conn = store.conn if isinstance(store, Store) else store
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        if "pinned" not in {r[1] for r in self.conn.execute("PRAGMA table_info(user_boards)")}:  # databases from before
            self.conn.execute("ALTER TABLE user_boards ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            self.conn.commit()

    def users_mode(self) -> bool:
        return False  # always the open single-user mode

    def bootstrap_admin(self) -> None:
        return None

    def session_user(self, token: str | None) -> dict[str, Any] | None:
        return None

    def user_by_email(self, email: str) -> dict[str, Any] | None:
        return None

    def entitlements(self, user: dict[str, Any] | None = None) -> dict[str, Any]:
        return dict(LOCAL_ENTITLEMENTS)

    def allowed_boards(self, user: dict[str, Any] | None = None) -> set[str]:
        return set(BUILTIN_BOARDS) | {f"u:{r['id']}" for r in self.conn.execute("SELECT id FROM user_boards")}

    def chat_used(self, uid: int) -> int:
        return 0

    def chat_consume(self, user: dict[str, Any] | None) -> int:
        return int(LOCAL_ENTITLEMENTS["chat_daily"])


class RateGate:
    """Tiny in-memory limiter (the web app uses it to cap model calls per hour)."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self._h: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            h = [t for t in self._h.get(key, []) if now - t < self.window]
            ok = len(h) < self.limit
            if ok:
                h.append(now)
            self._h[key] = h
            return ok


def public_user(user: dict[str, Any] | None, acc: Accounts) -> None:
    return None
