"""Background pipeline runs (one at a time) and the optional FS_INTERVAL scheduler."""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import pipeline
from ..config import load_config, parse_since
from ..eventstore import new_run_id

log = logging.getLogger("firstsignal.web")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunManager:
    def __init__(self, config_path: str | Path | None,
                 run_fn: Callable[..., dict[str, Any]] | None = None):
        self.config_path = config_path
        self.run_fn = run_fn  # None → firstsignal.pipeline.run (looked up at call time; patchable)
        self.runs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._active: str | None = None
        self._stop = threading.Event()
        self._scheduler: threading.Thread | None = None

    @property
    def active(self) -> str | None:
        return self._active

    def trigger(self, trigger: str = "manual") -> tuple[str, bool]:
        """Start a run in a background thread. Returns (run_id, started); started=False if one is active."""
        with self._lock:
            if self._active:
                return self._active, False
            rid = new_run_id()
            self._active = rid
            self.runs[rid] = {"id": rid, "status": "running", "trigger": trigger,
                              "started_at": _now(), "finished_at": None, "stats": None, "error": None}
        threading.Thread(target=self._work, args=(rid,), name=f"fs-run-{rid}", daemon=True).start()
        return rid, True

    def _work(self, rid: str) -> None:
        rec = self.runs[rid]
        try:
            cfg = load_config(self.config_path)
            since = parse_since(os.environ.get("FS_SINCE", "48h"))
            fn = self.run_fn or pipeline.run
            rec["stats"] = fn(cfg, since=since, dry_run=False, run_id=rid)
            rec["status"] = "done"
        except Exception as e:  # report, never kill the server
            log.exception("run %s failed", rid)
            rec["status"], rec["error"] = "failed", f"{type(e).__name__}: {e}"[:500]
        finally:
            rec["finished_at"] = _now()
            with self._lock:
                self._active = None

    def get(self, rid: str) -> dict[str, Any] | None:
        return self.runs.get(rid)

    def wait(self, rid: str, timeout: float = 10) -> None:
        """Block until run `rid` finishes (tests)."""
        for t in threading.enumerate():
            if t.name == f"fs-run-{rid}":
                t.join(timeout)

    def start_scheduler(self, interval: float) -> None:
        if self._scheduler or interval <= 0:
            return

        def loop() -> None:
            while not self._stop.is_set():
                rid, started = self.trigger("schedule")
                log.info("scheduled run %s (%s)", rid, "started" if started else "already running")
                self._stop.wait(interval)

        self._scheduler = threading.Thread(target=loop, name="fs-scheduler", daemon=True)
        self._scheduler.start()

    def stop(self) -> None:
        self._stop.set()
