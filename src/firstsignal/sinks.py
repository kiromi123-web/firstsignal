"""Output sinks: where rendered cards go. Missing credentials → sink skipped with a log line."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .cards import BJT
from .models import Card

log = logging.getLogger("firstsignal.sinks")
TG_LIMIT = 4000


class SinkSkipped(Exception):
    """Raised by a sink constructor when it cannot run (e.g. missing env)."""


def _env(*keys: str) -> list[str]:
    missing = [k for k in keys if not os.environ.get(k)]
    if missing:
        raise SinkSkipped(f"missing env {', '.join(missing)}")
    return [os.environ[k] for k in keys]


def slugify(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text.lower()).strip("-")
    return s[:limit].strip("-") or "card"


class Sink:
    name = "sink"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        self.config = config or {}
        self.client = client

    def send(self, card: Card, title: str = "") -> bool:
        raise NotImplementedError

    def _post(self, url: str, payload: dict[str, Any]) -> bool:
        client = self.client or httpx.Client(timeout=15.0)
        try:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            return True
        except httpx.HTTPError as e:
            log.warning("sink %s: send failed: %s", self.name, e)
            return False
        finally:
            if self.client is None:
                client.close()


class StdoutSink(Sink):
    name = "stdout"

    def send(self, card: Card, title: str = "") -> bool:
        print(card.markdown)
        print("-" * 60)
        return True


class MarkdownDirSink(Sink):
    """Writes data/cards/YYYY-MM-DD/<score>-<slug>.md (date in Beijing time)."""

    name = "markdown"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        super().__init__(config, client)
        self.root = Path(self.config.get("dir") or os.environ.get("FS_CARDS_DIR", "data/cards"))

    def path_for(self, card: Card, title: str = "") -> Path:
        day = card.created_at.astimezone(BJT).strftime("%Y-%m-%d")
        return self.root / day / f"{int(round(card.score)):03d}-{slugify(title or card.event_id)}.md"

    def send(self, card: Card, title: str = "") -> bool:
        path = self.path_for(card, title)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(card.markdown, encoding="utf-8")
        return True


class TelegramSink(Sink):
    name = "telegram"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        super().__init__(config, client)
        self.token, self.chat_id = _env("FS_TG_BOT_TOKEN", "FS_TG_CHAT_ID")

    def send(self, card: Card, title: str = "") -> bool:
        text = card.markdown if len(card.markdown) <= TG_LIMIT else card.markdown[:TG_LIMIT] + "\n…"
        return self._post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                          {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True})


class FeishuSink(Sink):
    name = "feishu"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        super().__init__(config, client)
        (self.url,) = _env("FS_FEISHU_WEBHOOK")

    def send(self, card: Card, title: str = "") -> bool:
        return self._post(self.url, {"msg_type": "text", "content": {"text": card.markdown}})


class WebhookSink(Sink):
    name = "webhook"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        super().__init__(config, client)
        (self.url,) = _env("FS_WEBHOOK_URL")

    def send(self, card: Card, title: str = "") -> bool:
        payload = {"event_id": card.event_id, "lens": card.lens, "score": card.score, "title": title,
                   "barrier_type": card.breakdown.barrier_type, "markdown": card.markdown,
                   "sent_at": datetime.now(timezone.utc).isoformat()}
        return self._post(self.url, payload)


SINKS: dict[str, type[Sink]] = {c.name: c for c in (StdoutSink, MarkdownDirSink, TelegramSink,
                                                      FeishuSink, WebhookSink)}


def build_sinks(specs: list[str | dict[str, Any]], client: httpx.Client | None = None) -> list[Sink]:
    """Instantiate sinks from config entries ("stdout" or {"name": "markdown", "dir": ...})."""
    out: list[Sink] = []
    for spec in specs:
        cfg = {"name": spec} if isinstance(spec, str) else dict(spec)
        name = cfg.get("name", "")
        cls = SINKS.get(name)
        if cls is None:
            log.warning("sink %s: unknown, skipped", name)
            continue
        try:
            out.append(cls(cfg, client))
        except SinkSkipped as e:
            log.info("sink %s: skipped (%s)", name, e)
    return out
