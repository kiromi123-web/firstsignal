"""Scrub secrets out of strings before they are stored or shown.

Error messages from HTTP clients often embed the full request URL (``...?apiKey=XXXX``) or
echo headers. Anything that ends up in the runs table, a source status, or an API response
goes through :func:`redact` / :func:`redact_obj` first.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Iterable

_SECRET_ENV_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|COOKIE|BEARER|CREDENTIAL)", re.I)
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # query-string / form style credentials
    (re.compile(r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|key|secret|"
                r"password|passwd|sig|signature|auth|client[_-]?secret)=([^&\s\"'<>]+)"), r"\1=***"),
    # header style
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 ***"),
    (re.compile(r"(?i)\b(x-api-key|authorization|cookie)(\"?\s*[:=]\s*\"?)[^\s\"',}]{6,}"), r"\1\2***"),
    # well-known key shapes
    (re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9_-]{12,}"), r"\1-***"),
    (re.compile(r"\b(ghp|gho|ghs|github_pat|hf|xox[abpr]|cfut)_[A-Za-z0-9_]{12,}"), r"\1_***"),
    (re.compile(r"\bapify_api_[A-Za-z0-9]{12,}"), "apify_api_***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
]
MIN_SECRET_LEN = 8  # shorter values are not scrubbed: replacing them would mangle ordinary text
_cache: tuple[int, list[str]] | None = None
_registered: set[str] = set()  # secrets kept outside the environment (source credentials saved in the DB)


def looks_secret(name: str) -> bool:
    """True for names such as META_ADS_TOKEN / BRAVE_API_KEY whose values are treated as secrets."""
    return bool(_SECRET_ENV_NAME.search(name))


def register_secrets(values: Iterable[Any]) -> None:
    """Scrub these values too, exactly like secret-looking env values. Kept for the life of the process,
    so an error recorded before a credential was replaced or removed still gets cleaned."""
    global _cache
    new = {v for v in values if isinstance(v, str) and len(v) >= MIN_SECRET_LEN} - _registered
    if new:
        _registered.update(new)
        _cache = None


def _env_secrets() -> list[str]:
    """Secret-looking env values plus registered ones (longest first), recomputed only when either changes."""
    global _cache
    sig = hash(frozenset(os.environ.items()))
    if _cache is None or _cache[0] != sig:
        vals = {v for k, v in os.environ.items() if v and len(v) >= MIN_SECRET_LEN and _SECRET_ENV_NAME.search(k)}
        _cache = (sig, sorted(vals | _registered, key=len, reverse=True))
    return _cache[1]


def redact(s: Any) -> Any:
    if not isinstance(s, str) or not s:
        return s
    for v in _env_secrets():
        if v in s:
            s = s.replace(v, "***")
    for pat, rep in _PATTERNS:
        s = pat.sub(rep, s)
    return s


class LogFilter(logging.Filter):
    """Scrubs log records in place. For loggers that print request URLs: httpx logs every request at INFO,
    and some APIs take the credential in the query string (Meta ``access_token=``, Polygon ``apiKey=``)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # malformed record: let logging report it as usual
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def redact_obj(o: Any) -> Any:
    if isinstance(o, str):
        return redact(o)
    if isinstance(o, dict):
        return {k: redact_obj(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [redact_obj(v) for v in o]
    return o
