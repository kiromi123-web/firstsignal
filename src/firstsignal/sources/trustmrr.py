"""TrustMRR: small startups whose revenue is read straight from their payment provider (Stripe, RevenueCat …).

Uses the two surfaces the site publishes for programs (see trustmrr.com/llms.txt): the free discovery endpoint
(25 most recently added + 25 fastest growing) and the public Markdown profile of a startup. No key, no page
scraping. Their API policy forbids cloning the listed businesses and bulk republication: use it as a lead.
Names and descriptions are user-written — untrusted text, like any post.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from ..models import RawItem
from ..storage import Store
from ._http import is_due, last_ts, make_client
from .base import Source, register

log = logging.getLogger("firstsignal.trustmrr")

BASE = "https://trustmrr.com"
KEY = "trustmrr"
_FOUNDED = re.compile(r"^- Founded date: (\d{4}-\d{2}-\d{2})", re.M)
_ABOUT = re.compile(r"^- (Value proposition|Problem solved|Target audience|Pricing|Business model): (.+)$", re.M)


def _usd(v: Any) -> str:
    return f"${float(v or 0):,.0f}"


@register
class TrustMRRSource(Source):
    """TrustMRR：收入经支付平台核实的小产品（官方公开接口）"""

    name = "trustmrr"
    layer = "money"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 store: Store | None = None):
        cfg = config or {}
        self.every_hours: float = float(cfg.get("every_hours", 3))
        self.min_usd: float = float(cfg.get("min_usd_30d", 100))      # below: a test payment, not a business
        self.max_usd: float = float(cfg.get("max_usd_30d", 100_000))  # above: too late / not a small operator
        self.max_new: int = int(cfg.get("max_new", 25))               # profile pages per round
        self.pause: float = float(cfg.get("pause_seconds", 1.0))
        self.store = store
        self.client = make_client(client, timeout=30.0)

    def _profile(self, slug: str) -> tuple[str, str]:
        """(founded date, extra lines) from the public Markdown page; empty when it cannot be read."""
        try:
            resp = self.client.get(f"{BASE}/startup/{slug}.md")
            resp.raise_for_status()
        except httpx.HTTPError as e:
            log.info("trustmrr %s: no profile (%s)", slug, type(e).__name__)
            return "", ""
        m = _FOUNDED.search(resp.text)
        return (m.group(1) if m else ""), " ".join(f"{k}: {v.strip()}" for k, v in _ABOUT.findall(resp.text))

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        if not is_due(self.store, KEY, self.every_hours, now):
            return []
        resp = self.client.get(f"{BASE}/api/ai/discovery")
        resp.raise_for_status()
        data = resp.json()
        out: list[RawItem] = []
        seen: set[str] = set()
        for group, label in (("fastestGrowingStartups", "fast"), ("recentlyAddedStartups", "new")):
            for s in data.get(group) or []:
                slug, desc = str(s.get("slug") or ""), (s.get("description") or "").strip()
                rev = s.get("revenue") or {}
                usd = float(rev.get("last30Days") or 0)
                # hidden name or no description = nothing to act on
                if not re.fullmatch(r"[\w.-]+", slug) or slug in seen or s.get("stealthMode") or not desc:
                    continue
                if not self.min_usd <= usd <= self.max_usd:
                    continue
                seen.add(slug)
                # one item per startup: its numbers move every hour, the lead does not
                if last_ts(self.store, f"{KEY}:{slug}") is not None or len(out) >= self.max_new:
                    continue
                if out:
                    time.sleep(self.pause)
                founded, about = self._profile(slug)
                provider = s.get("paymentProvider") or "its payment provider"
                text = (f"{_usd(usd)} revenue in the last 30 days, verified by TrustMRR through {provider}. "
                        f"MRR {_usd(rev.get('mrr'))}, all-time revenue {_usd(rev.get('total'))}. "
                        + (f"Founded {founded}. " if founded else "") + f"{desc} {about}").strip()
                out.append(RawItem(
                    source=self.name, layer=self.layer, external_id=slug, url=f"{BASE}/startup/{slug}",
                    title=f"{s.get('name') or slug}: {desc}"[:200] + f" ({_usd(usd)} verified revenue in 30 days)",
                    text=text[:1500], published_at=now,
                    metrics={"revenue_30d": round(usd), "mrr": round(float(rev.get("mrr") or 0)),
                             "revenue_total": round(float(rev.get("total") or 0)), "list": label,
                             "growth_30d": round(float(s.get("growth30d") or 0), 1),
                             "category": s.get("category"), "founded": founded or None, "provider": provider,
                             **({"linked_url": s["website"]} if s.get("website") else {})}))
        if self.store is not None:
            for it in out:
                self.store.add_snapshot(f"{KEY}:{it.external_id}", "ts", now.timestamp(), now)
            self.store.add_snapshot(KEY, "ts", now.timestamp(), now)
        return out
