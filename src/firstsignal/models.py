"""Core data models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

Layer = Literal["fact", "money", "hype", "discussion"]

# Lower rank wins ties when deciding first_source: facts beat chatter.
LAYER_RANK: dict[str, int] = {"fact": 0, "money": 1, "hype": 2, "discussion": 3}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RawItem(BaseModel):
    source: str
    layer: str
    external_id: str
    url: str
    title: str
    text: str = ""
    author: str | None = None
    published_at: datetime
    fetched_at: datetime = Field(default_factory=utcnow)
    metrics: dict[str, Any] = Field(default_factory=dict)


class Event(BaseModel):
    id: str
    canonical_key: str
    title: str
    items: list[RawItem] = Field(default_factory=list)
    first_seen: datetime
    first_source: str
    layer_first_seen: dict[str, datetime] = Field(default_factory=dict)
    entities: list[str] = Field(default_factory=list)
    board: str = "tech"
    meta: dict[str, Any] = Field(default_factory=dict)  # topic events: name, vendor, region_locked, spread


class ScoreBreakdown(BaseModel):
    components: dict[str, float] = Field(default_factory=dict)
    penalties: dict[str, float] = Field(default_factory=dict)
    total: float = 0.0
    reasons: list[str] = Field(default_factory=list)
    barrier_type: str = "无"
    hits: dict[str, list[str]] = Field(default_factory=dict)


class Card(BaseModel):
    event_id: str
    lens: str
    score: float
    breakdown: ScoreBreakdown
    markdown: str
    created_at: datetime = Field(default_factory=utcnow)
    review_due: datetime
