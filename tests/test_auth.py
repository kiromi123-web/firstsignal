from fastapi.testclient import TestClient

from firstsignal.config import load_config
from firstsignal.web.app import create_app


def _client(tmp_path, monkeypatch, user=None, pw=None):
    monkeypatch.setenv("FS_DB", str(tmp_path / "t.db"))
    for k, v in (("FS_AUTH_USER", user), ("FS_AUTH_PASS", pw)):
        if v:
            monkeypatch.setenv(k, v)
        else:
            monkeypatch.delenv(k, raising=False)
    cfg = load_config(None)
    cfg.db = str(tmp_path / "t.db")
    return TestClient(create_app(config=cfg))


def test_no_auth_by_default(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    assert c.get("/api/stats").status_code == 200


def test_auth_required_when_configured(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, "boss", "s3cret")
    assert c.get("/api/stats").status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/api/stats", auth=("boss", "wrong")).status_code == 401
    assert c.get("/api/stats", auth=("boss", "s3cret")).status_code == 200
