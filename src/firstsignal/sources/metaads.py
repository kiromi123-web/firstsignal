"""Meta Ad Library API (ads_archive): who is buying ads for AI products. Needs META_ADS_TOKEN.

Note: Meta only returns non-political ads (ad_type=ALL) for EU/UK delivery; for other
countries the archive is limited to political/issue ads. Configure `countries` accordingly.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client, parse_iso
from .base import Source, SourceSkipped, register

API = "https://graph.facebook.com/v21.0/ads_archive"
FIELDS = "id,page_name,ad_creative_link_titles,ad_creative_bodies,ad_delivery_start_time"


@register
class MetaAdsSource(Source):
    """Meta 广告库：AI 相关投放（官方 Ad Library API，需 META_ADS_TOKEN）"""

    name = "metaads"
    layer = "primary"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None,
                 token: str | None = None):
        cfg = config or {}
        self.keywords: list[str] = cfg.get("keywords", ["AI"])
        self.countries: list[str] = cfg.get("countries", ["US"])
        self.ad_type: str = cfg.get("ad_type", "ALL")
        self.limit: int = int(cfg.get("limit", 100))
        self.token = token if token is not None else os.environ.get("META_ADS_TOKEN")
        self._client = client

    def fetch(self, since: datetime) -> list[RawItem]:
        if not self.token:
            raise SourceSkipped("metaads: META_ADS_TOKEN not set")
        client = make_client(self._client)
        items: dict[str, RawItem] = {}
        for kw in self.keywords:
            resp = client.get(API, params={
                "access_token": self.token,
                "search_terms": kw,
                "ad_reached_countries": json.dumps(self.countries),
                "ad_type": self.ad_type,
                "ad_delivery_date_min": aware(since).strftime("%Y-%m-%d"),
                "fields": FIELDS,
                "limit": self.limit,
            })
            if resp.status_code >= 400:
                err = (resp.json() if "json" in resp.headers.get("content-type", "") else {}).get("error", {})
                raise RuntimeError(f"metaads: HTTP {resp.status_code} {err.get('message', '')}".strip())
            for ad in resp.json().get("data") or []:
                if ad.get("id") and ad["id"] not in items:
                    items[ad["id"]] = self._to_item(ad, kw)
        return list(items.values())

    def _to_item(self, ad: dict, kw: str) -> RawItem:
        titles = ad.get("ad_creative_link_titles") or []
        bodies = ad.get("ad_creative_bodies") or []
        page = ad.get("page_name") or ""
        return RawItem(
            source=self.name,
            layer=self.layer,
            external_id=str(ad["id"]),
            # ad_snapshot_url embeds the access token, so never store it
            url=f"https://www.facebook.com/ads/library/?id={ad['id']}",
            title=f"{page}: {titles[0]}" if titles else page,
            text=(bodies[0] if bodies else "")[:300],
            author=page or None,
            published_at=parse_iso(ad["ad_delivery_start_time"]),
            metrics={"search_term": kw, "page_name": page, "countries": self.countries},
        )
