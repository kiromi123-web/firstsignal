"""信源配置: DB-backed overrides on top of firstsignal.yaml, credentials, admin API, redaction."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from firstsignal import pipeline, redact
from firstsignal import source_config as sc
from firstsignal.config import Config, SourceConfig
from firstsignal.eventstore import EventStore
from firstsignal.sources import REGISTRY
from firstsignal.sources.hackernews import HackerNewsSource
from firstsignal.sources.metaads import MetaAdsSource
from firstsignal.storage import Store
from firstsignal.web import create_app

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(hours=48)
# Fake values with no recognisable key shape: only value-based redaction can catch them.
DB_VALUE = "stored-in-db-meta-value-0001"
ENV_VALUE = "from-real-env-meta-value-0002"
ALL_CREDS = [(name, cred) for name, creds in sc.SOURCE_ENV.items() for cred in creds]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    """No real credentials from the developer's shell, and a redactor that knows nothing yet."""
    for _, cred in ALL_CREDS:
        monkeypatch.delenv(cred, raising=False)
    for k in ("FS_DB", "FS_X_WATCHLIST", "FS_ADMIN_EMAIL", "FS_ADMIN_PASSWORD", "FS_AUTH_USER", "FS_AUTH_PASS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(redact, "_registered", set())
    monkeypatch.setattr(redact, "_cache", None)


@pytest.fixture
def store():
    s = Store()
    yield s
    s.close()


def yaml_cfg(db=":memory:"):
    return Config(db=db, llm=False, sinks=[], sources=[
        SourceConfig(name="hackernews", params={"keywords": ["MRR"], "hits_per_page": 50}),
        SourceConfig(name="x", enabled=False, params={"user_ids": ["1"]})])


# ── override layer ──
def test_table_is_created_idempotently_and_overrides_roundtrip(store):
    sc.SourceOverrides(store)
    ov = sc.SourceOverrides(store)  # second construction must not fail or wipe anything
    assert ov.all() == {}
    ov.update("hackernews", enabled=False)
    ov.update("hackernews", params={"hits_per_page": 10})  # leaves `enabled` untouched
    ov.set_secret("metaads", "META_ADS_TOKEN", f"  {DB_VALUE}\n")
    got = sc.SourceOverrides(store).all()
    assert got["hackernews"] == sc.Override(enabled=False, params={"hits_per_page": 10})
    assert got["metaads"] == sc.Override(secrets={"META_ADS_TOKEN": DB_VALUE})  # trimmed
    ov.update("hackernews", enabled=None, params=None)  # null clears both overrides
    assert sc.SourceOverrides(store).all()["hackernews"] == sc.Override()
    assert ov.delete_secret("metaads", "META_ADS_TOKEN") is True
    assert ov.delete_secret("metaads", "META_ADS_TOKEN") is False
    assert ov.delete_secret("reddit", "REDDIT_CLIENT_ID") is False  # no row at all
    assert sc.SourceOverrides(store).all()["metaads"].secrets == {}


def test_effective_sources_layers_overrides_on_yaml(store):
    cfg, ov = yaml_cfg(), sc.SourceOverrides(store)
    assert sc.effective_sources(cfg, ov.all()) == cfg.sources  # nothing saved → YAML as is
    ov.update("hackernews", enabled=False, params={"hits_per_page": 10})
    ov.update("x", enabled=True)
    ov.update("metaads", enabled=True, params={"countries": ["GB"]})  # registered, absent from YAML
    ov.update("v2ex", enabled=False)                                  # absent and off → stays out
    eff = {s.name: s for s in sc.effective_sources(cfg, ov.all())}
    assert list(eff) == ["hackernews", "x", "metaads"]
    assert eff["hackernews"].enabled is False
    assert eff["hackernews"].params == {"keywords": ["MRR"], "hits_per_page": 10}  # merged over YAML
    assert eff["x"].enabled is True and eff["x"].params == {"user_ids": ["1"]}
    assert eff["metaads"].enabled is True and eff["metaads"].params == {"countries": ["GB"]}
    assert cfg.sources[0].enabled is True and cfg.sources[0].params["hits_per_page"] == 50  # config not mutated


def test_validation(store):
    ov = sc.SourceOverrides(store)

    def rejected(fn, *args, status=400, **kw):
        with pytest.raises(sc.SourceConfigError) as e:
            fn(*args, **kw)
        assert e.value.status == status

    rejected(ov.update, "no_such_source", enabled=True, status=404)
    rejected(ov.set_secret, "no_such_source", "META_ADS_TOKEN", DB_VALUE, status=404)
    rejected(ov.delete_secret, "no_such_source", "META_ADS_TOKEN", status=404)
    rejected(ov.set_secret, "metaads", "X_BEARER_TOKEN", DB_VALUE)   # declared, but for another source
    rejected(ov.set_secret, "hackernews", "PATH", DB_VALUE)          # source takes no credentials
    rejected(ov.delete_secret, "metaads", "PATH")
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", "")
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", "   ")
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", None)
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", 12345678)
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", "short")    # could not be redacted reliably
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", "x" * (sc.MAX_SECRET_LEN + 1))
    rejected(ov.set_secret, "metaads", "META_ADS_TOKEN", "line-one\nline-two")
    ov.set_secret("metaads", "META_ADS_TOKEN", "x" * sc.MAX_SECRET_LEN)  # exactly at the cap is fine
    ov.set_secret("reddit", "REDDIT_USER_AGENT", "fs/1")                 # not a secret: no minimum length
    rejected(ov.update, "hackernews", enabled="yes")
    rejected(ov.update, "hackernews", enabled=1)
    rejected(ov.update, "hackernews", params=["a"])
    rejected(ov.update, "hackernews", params="{}")
    rejected(ov.update, "reddit", params={"client_secret": DB_VALUE})            # credentials never go in params
    rejected(ov.update, "rss", params={"feeds": [{"api_key": DB_VALUE}]})        # ... not even nested
    rejected(ov.update, "hackernews", params={"keywords": ["k" * sc.MAX_PARAMS_JSON]})
    assert "hackernews" not in ov.all() and "rss" not in ov.all()  # nothing was written by rejected calls


def test_malformed_rows_are_ignored_not_fatal(store):
    ov = sc.SourceOverrides(store)
    store.conn.execute("INSERT INTO source_overrides (name, enabled, params_json, secrets_json, updated_at) "
                       "VALUES ('metaads', 1, '{not json', '[1,2]', 'x')")
    assert ov.all()["metaads"] == sc.Override(enabled=True)


# ── pipeline ──
def test_pipeline_builds_sources_from_yaml_plus_overrides(store, monkeypatch):
    seen = []
    monkeypatch.setattr(MetaAdsSource, "fetch", lambda self, since: seen.append((self.token, self.countries)) or [])
    monkeypatch.setattr(HackerNewsSource, "fetch", lambda self, since: seen.append("hackernews") or [])
    cfg, ov = yaml_cfg(), sc.SourceOverrides(store)
    counts, skipped = pipeline.fetch_all(cfg, store, SINCE)
    assert counts == {"hackernews": 0} and skipped == {} and seen == ["hackernews"]  # no overrides → YAML only

    seen.clear()
    ov.update("hackernews", enabled=False)                            # admin turns a YAML source off
    ov.update("metaads", enabled=True, params={"countries": ["GB"]})  # ... and adds one YAML does not list
    ov.set_secret("metaads", "META_ADS_TOKEN", DB_VALUE)
    counts, skipped = pipeline.fetch_all(cfg, store, SINCE)
    assert counts == {"metaads": 0} and skipped == {}
    assert seen == [(DB_VALUE, ["GB"])]
    assert "META_ADS_TOKEN" not in os.environ  # only visible while the source was being built


def test_source_without_its_key_is_skipped_until_the_key_is_saved(store):
    cfg, ov = Config(db=":memory:", sinks=[]), sc.SourceOverrides(store)
    ov.update("metaads", enabled=True)
    _, skipped = pipeline.fetch_all(cfg, store, SINCE)
    assert "META_ADS_TOKEN not set" in skipped["metaads"]
    st = sc.state(cfg, ov.all(), "metaads")[0]
    assert st["enabled"] is True and st["missing_credentials"] == ["META_ADS_TOKEN"]


def test_real_env_var_wins_over_db_value(store, monkeypatch):
    cfg, ov = Config(db=":memory:", sinks=[]), sc.SourceOverrides(store)
    ov.set_secret("metaads", "META_ADS_TOKEN", DB_VALUE)

    def build():
        overrides = ov.all()
        return pipeline.make_source("metaads", {}, store, sc.stored_env("metaads", overrides)), \
            sc.state(cfg, overrides, "metaads")[0]["credentials"][0]

    src, cred = build()
    assert src.token == DB_VALUE and "META_ADS_TOKEN" not in os.environ
    assert cred == {"name": "META_ADS_TOKEN", "required": True, "configured": True, "source": "db", "stored": True}

    monkeypatch.setenv("META_ADS_TOKEN", ENV_VALUE)
    src, cred = build()
    assert src.token == ENV_VALUE and os.environ["META_ADS_TOKEN"] == ENV_VALUE  # env untouched afterwards
    assert cred["source"] == "env" and cred["configured"] is True and cred["stored"] is True

    monkeypatch.setenv("META_ADS_TOKEN", "   ")  # a blank variable (e.g. `META_ADS_TOKEN=` in compose) is not a value
    src, cred = build()
    assert src.token == DB_VALUE and cred["source"] == "db" and os.environ["META_ADS_TOKEN"] == "   "

    monkeypatch.delenv("META_ADS_TOKEN")
    ov.delete_secret("metaads", "META_ADS_TOKEN")
    src, cred = build()
    assert not src.token
    assert cred == {"name": "META_ADS_TOKEN", "required": True, "configured": False, "source": None, "stored": False}


def test_injected_env_restores_the_environment_even_on_error(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", ENV_VALUE)
    with pytest.raises(RuntimeError):
        with sc.injected_env({"META_ADS_TOKEN": DB_VALUE, "X_BEARER_TOKEN": DB_VALUE}):
            assert os.environ["META_ADS_TOKEN"] == DB_VALUE and os.environ["X_BEARER_TOKEN"] == ENV_VALUE
            assert sc.real_env("META_ADS_TOKEN") == "" and sc.real_env("X_BEARER_TOKEN") == ENV_VALUE
            raise RuntimeError("boom")
    assert "META_ADS_TOKEN" not in os.environ and os.environ["X_BEARER_TOKEN"] == ENV_VALUE


@pytest.mark.parametrize("name,cred", ALL_CREDS)
def test_every_declared_credential_is_read_by_its_source_at_construction(store, name, cred):
    """Guards SOURCE_ENV against drifting from the source modules: a wrong or lazily-read name fails here."""
    assert name in REGISTRY
    value = f"value-for-{cred.lower()}-0003"
    ov = sc.SourceOverrides(store)
    ov.set_secret(name, cred, value)
    src = pipeline.make_source(name, {}, store, sc.stored_env(name, ov.all()))
    assert value in [v for v in vars(src).values() if isinstance(v, str)]
    assert cred not in os.environ


def test_bad_params_override_skips_that_source_instead_of_failing_the_run(store, monkeypatch):
    monkeypatch.setattr(HackerNewsSource, "fetch", lambda self, since: [])
    cfg, ov = yaml_cfg(), sc.SourceOverrides(store)
    ov.update("metaads", enabled=True, params={"limit": "not-a-number"})
    counts, skipped = pipeline.fetch_all(cfg, store, SINCE)
    assert counts == {"hackernews": 0} and skipped["metaads"].startswith("ValueError")


# ── redaction of DB-stored credentials ──
def test_register_secrets_extends_value_redaction():
    assert DB_VALUE in redact.redact(f"boom {DB_VALUE}")  # unknown to the redactor so far
    redact.register_secrets([DB_VALUE, "tiny", None, 7])   # short / non-string values are ignored
    assert redact.redact(f"boom {DB_VALUE}") == "boom ***"
    assert redact.redact("a tiny thing") == "a tiny thing"


def test_request_log_lines_do_not_carry_the_token(caplog):
    """httpx logs every request URL at INFO, and Meta takes the token in the query string."""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": []}))
    src = MetaAdsSource({"keywords": ["AI"]}, client=httpx.Client(transport=transport), token=DB_VALUE)
    with caplog.at_level(logging.INFO, logger="httpx"):
        assert src.fetch(SINCE) == []
    assert "HTTP Request: GET https://graph.facebook.com" in caplog.text
    assert DB_VALUE not in caplog.text and "access_token=***" in caplog.text


def test_db_stored_secret_never_reaches_stats_logs_or_api(tmp_path, monkeypatch, caplog):
    db = str(tmp_path / "fs.db")
    cfg = Config(db=db, llm=False, sinks=[])
    store = Store(db)
    ov = sc.SourceOverrides(store)
    ov.update("metaads", enabled=True)
    ov.set_secret("metaads", "META_ADS_TOKEN", DB_VALUE)

    def failing_fetch(self, since):
        # the value starts 15 chars before the 200-char cut: truncating before scrubbing would leak its head
        raise RuntimeError("upstream said no " + "." * 142 + f" credential {self.token} was rejected")

    monkeypatch.setattr(MetaAdsSource, "fetch", failing_fetch)
    # a fresh process: nothing registered yet, the pipeline has to learn the value from the DB itself
    monkeypatch.setattr(redact, "_registered", set())
    with caplog.at_level(logging.DEBUG):
        stats = pipeline.run(cfg, since=timedelta(hours=48), sinks=[], store=store, now=NOW)
    reason = stats["skipped_sources"]["metaads"]
    assert reason.startswith("RuntimeError: upstream said no") and len(reason) <= 200
    raw = store.conn.execute("SELECT stats_json FROM runs WHERE id=?", (stats["run_id"],)).fetchone()[0]
    for text in (json.dumps(stats, default=str), raw, caplog.text):
        assert DB_VALUE not in text and DB_VALUE[:12] not in text
    assert "source metaads: failed" in caplog.text

    # A row written by some older build that did not scrub, read by a web process that just started:
    # startup has to load the saved credentials before anything is served.
    EventStore(store).start_run("legacyrun001")
    store.conn.execute("UPDATE runs SET status='done', finished_at=?, stats_json=? WHERE id='legacyrun001'",
                       ((NOW + timedelta(minutes=5)).isoformat(),
                        json.dumps({"items": {}, "skipped_sources": {"metaads": f"HTTP 400 for {DB_VALUE}"}})))
    store.conn.commit()
    ov.delete_secret("metaads", "META_ADS_TOKEN")           # removed values stay scrubbed in this process
    ov.set_secret("metaads", "META_ADS_TOKEN", DB_VALUE)
    store.close()
    monkeypatch.setattr(redact, "_registered", set())
    monkeypatch.setattr(redact, "_cache", None)
    client = TestClient(create_app(config=cfg))
    for path in ("/api/sources", "/api/stats", "/api/admin/sources", "/api/runs/legacyrun001",
                 f"/api/runs/{stats['run_id']}"):
        r = client.get(path)
        assert r.status_code == 200 and DB_VALUE not in r.text, path
    by_name = {s["name"]: s for s in client.get("/api/sources").json()["sources"]}
    assert by_name["metaads"]["skipped_reason"] == "HTTP 400 for ***"


# ── admin API ──
@pytest.fixture
def open_client(tmp_path):
    """Open (single-user) mode, like tests/test_web.py: everyone is the admin."""
    return TestClient(create_app(config=yaml_cfg(str(tmp_path / "fs.db"))))


def test_api_lists_config_state_for_every_registered_source(open_client):
    rows = open_client.get("/api/admin/sources").json()["sources"]
    assert [r["name"] for r in rows[:2]] == ["hackernews", "x"]  # YAML order first
    assert {r["name"] for r in rows} == set(REGISTRY)
    by_name = {r["name"]: r for r in rows}
    assert by_name["hackernews"] == {
        "name": "hackernews", "in_yaml": True, "yaml_enabled": True, "enabled": True, "enabled_override": None,
        "params_override": None, "credentials": [], "missing_credentials": []}
    assert by_name["x"]["enabled"] is False and by_name["x"]["missing_credentials"] == ["X_BEARER_TOKEN"]
    meta = by_name["metaads"]
    assert meta["in_yaml"] is False and meta["yaml_enabled"] is None and meta["enabled"] is False
    assert meta["credentials"] == [{"name": "META_ADS_TOKEN", "required": True, "configured": False,
                                    "source": None, "stored": False}]
    assert [c["name"] for c in by_name["reddit"]["credentials"]] == \
        ["REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USER_AGENT"]
    assert by_name["github"]["credentials"][0]["required"] is False and by_name["github"]["missing_credentials"] == []


def test_api_enable_configure_and_remove(open_client, monkeypatch):
    c = open_client
    r = c.patch("/api/admin/sources/metaads", json={"enabled": True, "params": {"countries": ["GB"]}})
    assert r.status_code == 200
    src = r.json()["source"]
    assert src["enabled"] is True and src["enabled_override"] is True and src["params_override"] == {"countries": ["GB"]}
    assert src["missing_credentials"] == ["META_ADS_TOKEN"]

    r = c.put("/api/admin/sources/metaads/credentials/META_ADS_TOKEN", json={"value": DB_VALUE})
    assert r.status_code == 200
    cred = r.json()["source"]["credentials"][0]
    assert cred == {"name": "META_ADS_TOKEN", "required": True, "configured": True, "source": "db", "stored": True}
    assert r.json()["source"]["missing_credentials"] == []

    row = {s["name"]: s for s in c.get("/api/sources").json()["sources"]}["metaads"]  # the 信源 page's data
    assert row["enabled"] and row["configured"] and not row["in_yaml"] and row["missing_env"] == []
    assert row["credentials"] == [cred] and row["registered"] is True
    stats_row = {s["name"]: s for s in c.get("/api/stats").json()["sources"]}["metaads"]
    assert stats_row["enabled"] is True

    monkeypatch.setenv("META_ADS_TOKEN", ENV_VALUE)  # a real variable takes over, the saved one is kept
    cred = c.get("/api/admin/sources").json()["sources"]
    cred = {s["name"]: s for s in cred}["metaads"]["credentials"][0]
    assert cred["source"] == "env" and cred["stored"] is True
    monkeypatch.delenv("META_ADS_TOKEN")

    r = c.patch("/api/admin/sources/hackernews", json={"enabled": False})  # only `enabled`: params untouched
    assert r.json()["source"]["enabled"] is False and r.json()["source"]["yaml_enabled"] is True
    r = c.patch("/api/admin/sources/hackernews", json={"enabled": None})   # null → back to what YAML says
    assert r.json()["source"]["enabled"] is True and r.json()["source"]["enabled_override"] is None

    r = c.delete("/api/admin/sources/metaads/credentials/META_ADS_TOKEN")
    assert r.status_code == 200 and r.json()["removed"] is True
    assert r.json()["source"]["credentials"][0]["configured"] is False
    assert c.delete("/api/admin/sources/metaads/credentials/META_ADS_TOKEN").json()["removed"] is False


def test_api_policy_page_follows_the_switch(open_client):
    assert open_client.get("/api/policy").json()["enabled"] is False  # not in this YAML
    open_client.patch("/api/admin/sources/policy_watch", json={"enabled": True})
    assert open_client.get("/api/policy").json()["enabled"] is True


def test_api_validation(open_client):
    c = open_client
    cred_url = "/api/admin/sources/metaads/credentials/META_ADS_TOKEN"
    assert c.patch("/api/admin/sources/no_such_source", json={"enabled": True}).status_code == 404
    assert c.put("/api/admin/sources/no_such_source/credentials/META_ADS_TOKEN", json={"value": DB_VALUE}).status_code == 404
    assert c.delete("/api/admin/sources/no_such_source/credentials/META_ADS_TOKEN").status_code == 404
    assert c.put("/api/admin/sources/metaads/credentials/X_BEARER_TOKEN", json={"value": DB_VALUE}).status_code == 400
    assert c.put("/api/admin/sources/hackernews/credentials/PATH", json={"value": DB_VALUE}).status_code == 400
    assert c.delete("/api/admin/sources/metaads/credentials/PATH").status_code == 400
    for body in ({}, {"value": ""}, {"value": "short"}, {"value": 5}, {"value": "x" * (sc.MAX_SECRET_LEN + 1)}):
        assert c.put(cred_url, json=body).status_code == 400, body
    assert c.put(cred_url, json=[DB_VALUE]).status_code == 400
    assert c.put(cred_url, content=b"{not json", headers={"Content-Type": "application/json"}).status_code == 400
    for body in ({}, {"other": 1}, {"enabled": "yes"}, {"params": [1]}, {"params": "x"},
                 {"params": {"client_secret": DB_VALUE}}):
        assert c.patch("/api/admin/sources/metaads", json=body).status_code == 400, body
    meta = {s["name"]: s for s in c.get("/api/admin/sources").json()["sources"]}["metaads"]
    assert meta["enabled_override"] is None and meta["params_override"] is None and not meta["credentials"][0]["stored"]
    assert DB_VALUE not in c.patch("/api/admin/sources/metaads", json={"params": {"client_secret": DB_VALUE}}).text


def test_secret_values_never_appear_in_any_api_response(open_client, monkeypatch):
    c = open_client
    monkeypatch.setattr(pipeline, "run", lambda config, since, dry_run, run_id: {"run_id": run_id, "items": {}})
    values = {cred: f"never-show-{cred.lower()}-0004" for _, cred in ALL_CREDS}
    bodies = []
    for name, cred in ALL_CREDS:
        bodies.append(c.patch(f"/api/admin/sources/{name}", json={"enabled": True}))
        bodies.append(c.put(f"/api/admin/sources/{name}/credentials/{cred}", json={"value": values[cred]}))
    rid = c.post("/api/run").json()["run_id"]
    c.app.state.runner.wait(rid)
    for path in ("/api/admin/sources", "/api/sources", "/api/stats", "/api/stats?board=stocks", "/api/policy",
                 "/api/cards", "/api/events", "/api/auth/me", "/api/boards", "/api/follows",
                 f"/api/runs/{rid}", "/", "/healthz"):
        r = c.get(path)
        assert r.status_code == 200, path
        bodies.append(r)
    bodies.append(c.put("/api/admin/sources/metaads/credentials/META_ADS_TOKEN", json={"value": "x"}))  # rejected
    bodies.append(c.patch("/api/admin/sources/metaads", json={"params": {"countries": ["GB"]}}))
    st = Store(c.app.state.config.db)  # the values really are stored, so their absence below means something
    saved = sc.SourceOverrides(st).all()
    st.close()
    assert all(saved[name].secrets[cred] == values[cred] for name, cred in ALL_CREDS)
    for name, cred in ALL_CREDS:
        bodies.append(c.delete(f"/api/admin/sources/{name}/credentials/{cred}"))
    assert all(r.status_code == 200 for r in bodies[:2 * len(ALL_CREDS)] + bodies[-len(ALL_CREDS):])
    for r in bodies:
        for v in values.values():
            assert v not in r.text and v[:16] not in r.text, r.request.url


