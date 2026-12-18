"""Optional HTTP Basic auth for the whole web UI + API.

Enabled only when both FS_AUTH_USER and FS_AUTH_PASS are set, so local use stays zero-config.
"""

from __future__ import annotations

import base64
import os
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response


def auth_credentials() -> tuple[str, str] | None:
    user, pw = os.getenv("FS_AUTH_USER"), os.getenv("FS_AUTH_PASS")
    return (user, pw) if user and pw else None


class BasicAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, user: str, password: str):
        super().__init__(app)
        self._user, self._pw = user, password

    def _ok(self, header: str | None) -> bool:
        if not header or not header.lower().startswith("basic "):
            return False
        try:
            user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        return secrets.compare_digest(user, self._user) and secrets.compare_digest(pw, self._pw)

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/healthz" or self._ok(request.headers.get("authorization")):
            return await call_next(request)
        return Response("需要登录 / Authentication required", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="FirstSignal", charset="UTF-8"'})
