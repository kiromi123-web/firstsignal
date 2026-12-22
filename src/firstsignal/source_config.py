"""Admin-managed source settings kept in SQLite, layered on top of firstsignal.yaml.

One row per source holds an optional `enabled` override, an optional `params` override (merged over the
YAML params) and named credentials. A credential reaches its source the way a real environment variable
would: it is placed in ``os.environ`` only while that source is being constructed, and a real, non-empty
environment variable always wins. Sources therefore have to read their credentials in ``__init__``
(tests/test_source_config.py checks this for every name declared in SOURCE_ENV).

Credential values are stored as plain text in the database, i.e. they are as protected as the .env file
next to it. They are registered with :mod:`firstsignal.redact` whenever they are loaded or saved, and
:func:`state` only ever reports whether a credential is set and where it comes from.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

from .config import Config, SourceConfig
from .redact import MIN_SECRET_LEN, looks_secret, register_secrets
from .sources import REGISTRY
from .storage import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_overrides (
    name TEXT PRIMARY KEY, enabled INTEGER, params_json TEXT,
    secrets_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL
);
"""

# The one place that says which environment variables a source reads, each checked against the source
# module. True = the source is skipped without it; False = optional (higher quota / extra data).
SOURCE_ENV: dict[str, dict[str, bool]] = {
    "metaads": {"META_ADS_TOKEN": True},
    "reddit": {"REDDIT_CLIENT_ID": True, "REDDIT_CLIENT_SECRET": True, "REDDIT_USER_AGENT": True},
    "x": {"X_BEARER_TOKEN": True},
    "reddit_apify": {"APIFY_TOKEN": True},
    "brave_search": {"BRAVE_API_KEY": True},
    "polygon_movers": {"POLYGON_API_KEY": True},
    "producthunt": {"PRODUCTHUNT_TOKEN": False},
    "github": {"GITHUB_TOKEN": False},
    "github_trending": {"GITHUB_TOKEN": False},
    "huggingface": {"HF_TOKEN": False},
    "v2ex": {"V2EX_TOKEN": False},
}
# Optional variables read once at import time: only a real environment variable plus a restart can set
# them, so they are shown as a hint and cannot be saved from the console.
ENV_ONLY: dict[str, list[str]] = {"sec_edgar": ["FS_SEC_USER_AGENT"]}

MAX_SECRET_LEN = 4096
MAX_PARAMS_JSON = 20000
# Credentials belong in the secrets column, never in params (params are shown back to the admin).
_SECRET_PARAM = re.compile(r"(?i)(secret|passw|token|api[_-]?key|cookie|bearer|credential|authorization|client[_-]?id)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_UNSET: Any = object()


class SourceConfigError(ValueError):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


@dataclass
class Override:
    enabled: bool | None = None
    params: dict[str, Any] | None = None
    secrets: dict[str, str] = field(default_factory=dict)


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _loads(raw: str | None) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _check_source(name: str) -> None:
    if name not in REGISTRY:
        raise SourceConfigError("信源不存在", 404)


def _check_credential(name: str, cred: str) -> None:
    _check_source(name)
    if cred not in SOURCE_ENV.get(name, {}):
        raise SourceConfigError("这个信源不使用该密钥")


def _secret_param(obj: Any) -> str | None:
    """First dict key anywhere in `obj` that looks like a credential."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _SECRET_PARAM.search(str(k)):
                return str(k)
            found = _secret_param(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _secret_param(v)
            if found:
                return found
    return None


class SourceOverrides:
    """Thin layer over the Store connection; the table is created on first use."""

    def __init__(self, store: Store | sqlite3.Connection):
        self.conn = store.conn if isinstance(store, Store) else store
        self.conn.executescript(SCHEMA)

    def all(self) -> dict[str, Override]:
        out: dict[str, Override] = {}
        for row in self.conn.execute("SELECT name, enabled, params_json, secrets_json FROM source_overrides"):
            name, enabled, params, secrets = row[0], row[1], _loads(row[2]), _loads(row[3])
            out[name] = Override(
                enabled=None if enabled is None else bool(enabled),
                params=params if isinstance(params, dict) else None,
                secrets={k: v for k, v in (secrets if isinstance(secrets, dict) else {}).items()
                         if isinstance(v, str) and v})
        register_secrets(v for ov in out.values() for v in ov.secrets.values())
        return out

    def _touch(self, name: str) -> None:
        self.conn.execute("INSERT INTO source_overrides (name, updated_at) VALUES (?,?) "
                          "ON CONFLICT(name) DO UPDATE SET updated_at=excluded.updated_at", (name, _iso()))

    def _secrets(self, name: str) -> dict[str, str]:
        row = self.conn.execute("SELECT secrets_json FROM source_overrides WHERE name=?", (name,)).fetchone()
        data = _loads(row[0]) if row else None
        return data if isinstance(data, dict) else {}

    def update(self, name: str, enabled: Any = _UNSET, params: Any = _UNSET) -> None:
        """Set (or, with None, clear) the enabled / params override. Arguments left out stay untouched."""
        _check_source(name)
        if enabled is not _UNSET and enabled is not None and not isinstance(enabled, bool):
            raise SourceConfigError("enabled 只能是 true、false 或 null")
        params_json = None
        if params is not _UNSET and params is not None:
            if not isinstance(params, dict):
                raise SourceConfigError("参数必须是 JSON 对象")
            if _secret_param(params):
                raise SourceConfigError("参数里不能放密钥，请用「配置密钥」保存")
            try:
                params_json = json.dumps(params, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError):
                raise SourceConfigError("参数必须是 JSON 对象") from None
            if len(params_json) > MAX_PARAMS_JSON:
                raise SourceConfigError(f"参数太长（最多 {MAX_PARAMS_JSON} 个字符）")
        with self.conn:
            self._touch(name)
            if enabled is not _UNSET:
                self.conn.execute("UPDATE source_overrides SET enabled=? WHERE name=?",
                                  (None if enabled is None else int(enabled), name))
            if params is not _UNSET:
                self.conn.execute("UPDATE source_overrides SET params_json=? WHERE name=?", (params_json, name))

    def set_secret(self, name: str, cred: str, value: Any) -> None:
        _check_credential(name, cred)
        if not isinstance(value, str) or not value.strip():
            raise SourceConfigError("密钥不能为空")
        value = value.strip()
        if len(value) > MAX_SECRET_LEN:
            raise SourceConfigError(f"密钥太长（最多 {MAX_SECRET_LEN} 个字符）")
        if _CONTROL.search(value):
            raise SourceConfigError("密钥里不能有换行等不可见字符")
        if looks_secret(cred) and len(value) < MIN_SECRET_LEN:
            raise SourceConfigError(f"密钥太短（至少 {MIN_SECRET_LEN} 个字符）")
        register_secrets([value])
        with self.conn:
            self._touch(name)  # takes the write lock before the read below
            secrets = self._secrets(name)
            secrets[cred] = value
            self.conn.execute("UPDATE source_overrides SET secrets_json=? WHERE name=?",
                              (json.dumps(secrets, ensure_ascii=False), name))

    def delete_secret(self, name: str, cred: str) -> bool:
        """Remove a stored credential; False if there was none."""
        _check_credential(name, cred)
        with self.conn:
            # the UPDATE takes the write lock before the read below (and matches nothing if there is no row)
            self.conn.execute("UPDATE source_overrides SET updated_at=? WHERE name=?", (_iso(), name))
            secrets = self._secrets(name)
            if cred not in secrets:
                return False
            del secrets[cred]
            self.conn.execute("UPDATE source_overrides SET secrets_json=? WHERE name=?",
                              (json.dumps(secrets, ensure_ascii=False), name))
        return True


def effective_sources(cfg: Config, overrides: dict[str, Override]) -> list[SourceConfig]:
    """YAML sources with overrides applied, followed by registered sources that only the admin switched on."""
    out: list[SourceConfig] = []
    for sc in cfg.sources:
        ov = overrides.get(sc.name)
        if ov is None:
            out.append(sc)
            continue
        out.append(SourceConfig(name=sc.name, enabled=sc.enabled if ov.enabled is None else ov.enabled,
                                params={**sc.params, **(ov.params or {})}))
    in_yaml = {sc.name for sc in cfg.sources}
    for name in sorted(overrides):
        ov = overrides[name]
        if name not in in_yaml and name in REGISTRY and ov.enabled:
            out.append(SourceConfig(name=name, enabled=True, params=dict(ov.params or {})))
    return out


# ── credentials as environment variables ──
_env_lock = threading.RLock()
_injected: set[str] = set()  # names currently in os.environ only because injected_env put them there


def real_env(name: str) -> str:
    """Value set outside this module: '' when unset, blank, or present only through injected_env."""
    with _env_lock:
        return "" if name in _injected else (os.environ.get(name) or "").strip()


def stored_env(name: str, overrides: dict[str, Override]) -> dict[str, str]:
    """Saved credentials of source `name` that no real environment variable provides."""
    ov = overrides.get(name)
    if ov is None:
        return {}
    return {k: ov.secrets[k] for k in SOURCE_ENV.get(name, {}) if ov.secrets.get(k) and not real_env(k)}


@contextmanager
def injected_env(values: dict[str, str]) -> Iterator[None]:
    """Expose `values` as environment variables inside the block, then restore the environment.

    The environment is process-wide, so the block must stay short (constructing one source) and is
    serialized by a lock; real variables are never overwritten."""
    with _env_lock:
        saved: dict[str, str | None] = {}
        for k, v in values.items():
            if k not in _injected and not (os.environ.get(k) or "").strip():
                saved[k] = os.environ.get(k)
                os.environ[k] = v
                _injected.add(k)
        try:
            yield
        finally:
            for k, prev in saved.items():
                _injected.discard(k)
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev


# ── state for the admin console (never contains credential values) ──
def _state_of(name: str, yaml: dict[str, SourceConfig], effective: dict[str, SourceConfig],
              overrides: dict[str, Override]) -> dict[str, Any]:
    ov = overrides.get(name) or Override()
    creds = []
    for cred, required in SOURCE_ENV.get(name, {}).items():
        stored = bool(ov.secrets.get(cred))
        origin = "env" if real_env(cred) else "db" if stored else None
        creds.append({"name": cred, "required": required, "configured": origin is not None,
                      "source": origin, "stored": stored})
    return {
        "name": name,
        "in_yaml": name in yaml,
        "yaml_enabled": yaml[name].enabled if name in yaml else None,
        "enabled": bool(name in effective and effective[name].enabled),
        "enabled_override": ov.enabled,
        "params_override": ov.params,
        "credentials": creds,
        "missing_credentials": [c["name"] for c in creds if c["required"] and not c["configured"]],
    }


def state(cfg: Config, overrides: dict[str, Override], name: str | None = None) -> list[dict[str, Any]]:
    """Config state of every registered source (YAML order first), or of just `name`."""
    yaml = {s.name: s for s in cfg.sources}
    effective = {s.name: s for s in effective_sources(cfg, overrides)}
    names = [name] if name is not None else \
        [n for n in yaml if n in REGISTRY] + sorted(n for n in REGISTRY if n not in yaml)
    return [_state_of(n, yaml, effective, overrides) for n in names]
