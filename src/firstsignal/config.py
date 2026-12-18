"""firstsignal.yaml loading."""

from __future__ import annotations

import os
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from .lens import DEFAULT_LENS

LENS_DIR = DEFAULT_LENS.parent


class SourceConfig(BaseModel):
    name: str
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)


class Thresholds(BaseModel):
    min_score: float = 60        # >= this: full card, pushed immediately
    candidate_score: float = 50  # [candidate_score, min_score): listed in the once-a-day candidate digest
    max_cards: int = 5


class Config(BaseModel):
    db: str = "data/firstsignal.db"
    lens: str = "barrier_gap"
    llm: bool = True  # enrich only if FS_LLM_* env is also set
    thresholds: Thresholds = Field(default_factory=Thresholds)
    sources: list[SourceConfig] = Field(default_factory=list)
    sinks: list[str | dict[str, Any]] = Field(default_factory=lambda: ["stdout"])

    @property
    def enabled_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.enabled]

    def lens_path(self) -> Path:
        """`lens` may be a bare name (lenses/<name>.yaml) or a path to a YAML file."""
        p = Path(self.lens)
        if p.suffix in (".yaml", ".yml"):
            return p
        return LENS_DIR / f"{self.lens}.yaml"


def load_config(path: str | Path | None = None) -> Config:
    """Load YAML config; `FS_DB` env overrides the db path. No file → defaults."""
    data: dict[str, Any] = {}
    if path is not None:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    for i, s in enumerate(data.get("sources") or []):
        if isinstance(s, str):
            data["sources"][i] = {"name": s}
    cfg = Config.model_validate(data)
    if os.environ.get("FS_DB"):
        cfg.db = os.environ["FS_DB"]
    return cfg


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal KEY=VALUE loader; never overrides variables already set; empty values ignored."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.split(" #")[0].strip().strip("'\"")
        if val and key.strip() not in os.environ:
            os.environ[key.strip()] = val


_SINCE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_since(value: str) -> timedelta:
    """'48h' → timedelta(hours=48). Units: m, h, d, w."""
    m = _SINCE_RE.match(value.lower())
    if not m:
        raise ValueError(f"bad duration {value!r}; use e.g. 30m, 48h, 7d, 2w")
    return timedelta(**{_UNITS[m.group(2)]: float(m.group(1))})
