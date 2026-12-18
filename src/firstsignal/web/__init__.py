"""Web UI + HTTP API (`firstsignal serve`)."""

from .app import create_app

__all__ = ["create_app"]
