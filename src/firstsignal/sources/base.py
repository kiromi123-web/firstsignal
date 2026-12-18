"""Source abstraction and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Callable, TypeVar

from ..models import RawItem


class SourceSkipped(Exception):
    """Raised when a source cannot run (e.g. missing credentials)."""


class Source(ABC):
    name: str = ""
    layer: str = ""
    board: str = "tech"  # tech (科技应用) | stocks (股票) | crypto (加密货币)

    @abstractmethod
    def fetch(self, since: datetime) -> list[RawItem]:
        """Return items published at or after `since`."""


REGISTRY: dict[str, type[Source]] = {}

S = TypeVar("S", bound=type[Source])


def register(cls: S) -> S:
    if not cls.name:
        raise ValueError(f"{cls.__name__} must define a name")
    if cls.name in REGISTRY:
        raise ValueError(f"duplicate source name: {cls.name}")
    REGISTRY[cls.name] = cls
    return cls


def get_source(name: str) -> type[Source]:
    return REGISTRY[name]
