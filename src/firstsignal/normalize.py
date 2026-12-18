"""URL canonicalization, event keys and title tokens."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS = {"ref", "fbclid", "gclid", "ref_src", "source"}
STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with",
    "is", "are", "by", "at", "from", "as", "it", "its", "this", "that",
    "show", "hn", "ask", "new", "via",
}
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#.\-]*|[\u4e00-\u9fff]")


# Query parameters that name the page itself (youtube.com/watch?v=…, m.baidu.com/s?word=…, cninfo …?announcementId=…).
# Every other parameter is dropped from the event key, so ?uo=2 / ?hl=en / ?referrer=… variants still merge.
# Without this, all YouTube videos (and all Baidu hot searches, all cninfo filings) shared one key and
# clustered into one giant event titled after whichever item came first.
ID_PARAMS = {"v", "id", "p", "word", "wd", "q", "announcementid", "abstract_id", "aid", "tid", "docid",
             "articleid", "newsid", "itemid", "story_fbid", "bvid", "vid"}


def _is_tracking(key: str) -> bool:
    k = key.lower()
    return k.startswith("utm_") or k in TRACKING_PARAMS


def canonical_url(url: str) -> str:
    """Normalize a URL: lowercase host, strip www, tracking params, fragment, trailing slash."""
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    scheme = (parts.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    path = parts.path or ""
    if len(path) > 1:
        path = path.rstrip("/")
    if path == "/":
        path = ""
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)]
    return urlunsplit((scheme, host, path, urlencode(query), ""))


def _hn_item_id(parts) -> str | None:
    for k, v in parse_qsl(parts.query):
        if k == "id":
            return v
    return None


def canonical_key(url: str, linked_url: str | None = None) -> str:
    """Stable key for an event.

    github.com/owner/repo -> gh:owner/repo; huggingface.co/x/y -> hf:x/y
    (datasets/spaces keep their prefix); HN items resolve to linked_url when given;
    otherwise domain+path.
    """
    cu = canonical_url(url)
    if not cu:
        return ""
    parts = urlsplit(cu)
    host = parts.hostname or ""
    segs = [s for s in parts.path.split("/") if s]

    if host == "news.ycombinator.com":
        if linked_url and canonical_url(linked_url) and "ycombinator.com" not in linked_url:
            return canonical_key(linked_url)
        item = _hn_item_id(parts)
        return f"hn:{item}" if item else f"{host}{parts.path}"

    if host == "github.com" and len(segs) >= 2:
        return f"gh:{segs[0].lower()}/{segs[1].lower().removesuffix('.git')}"

    if host in ("huggingface.co", "hf.co") and segs:
        if segs[0] in ("datasets", "spaces") and len(segs) >= 3:
            return f"hf:{segs[0]}/{segs[1]}/{segs[2]}".lower()
        if len(segs) >= 2 and segs[0] not in ("datasets", "spaces", "papers", "blog"):
            return f"hf:{segs[0]}/{segs[1]}".lower()
        return f"hf:{'/'.join(segs)}".lower()

    ids = sorted((k, v) for k, v in parse_qsl(parts.query) if k.lower() in ID_PARAMS and v)
    return f"{host}{parts.path}" + (f"?{urlencode(ids)}" if ids else "")


def title_tokens(title: str) -> set[str]:
    """Lowercased content tokens with stopwords removed."""
    toks = _TOKEN_RE.findall((title or "").lower())
    return {t.strip(".-") for t in toks if t.strip(".-") and t not in STOPWORDS}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)
