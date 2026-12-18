"""Open-source edition: one local user, no account system."""

from fastapi.testclient import TestClient

from firstsignal.accounts import Accounts
from firstsignal.config import Config
from firstsignal.storage import Store
from firstsignal.web import create_app


def client(tmp_path, monkeypatch):
    monkeypatch.delenv("FS_DB", raising=False)
    monkeypatch.setattr("firstsignal.custom_boards.run_async", lambda bid, db: True)
    return TestClient(create_app(config=Config(db=str(tmp_path / "fs.db"), sinks=[], sources=[])))


def test_every_request_is_the_local_admin(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    me = c.get("/api/auth/me").json()
    assert me["users_mode"] is False and me["is_admin"] is True and me["user"] is None
    assert {b["id"] for b in me["boards"]} == {"tech", "cn", "stocks", "crypto"} and me["locked_boards"] == []
    for path in ("/api/events", "/api/events?board=crypto", "/api/stats", "/api/sources", "/api/policy",
                 "/api/cards", "/api/boards", "/api/follows", "/api/projects", "/api/launch/profile"):
        assert c.get(path).status_code == 200, path


def test_no_login_or_user_admin_routes(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    for path in ("/api/auth/login", "/api/auth/register", "/api/auth/logout", "/api/auth/password",
                 "/api/admin/users", "/api/admin/invites"):
        assert c.post(path, json={}).status_code in (404, 405), path
    assert c.get("/api/admin/overview").status_code == 404
    assert c.get("/welcome", follow_redirects=False).status_code in (302, 307)


def test_custom_boards_work_without_accounts(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    b = c.post("/api/boards", json={"name": "AI 短剧", "keywords_zh": ["AI 短剧"]}).json()
    assert b["board"] == f"u:{b['id']}"
    assert c.get(f"/api/events?board={b['board']}").status_code == 200
    assert [x["name"] for x in c.get("/api/auth/me").json()["custom_boards"]] == ["AI 短剧"]
    st = Store(str(tmp_path / "fs.db"))
    assert Accounts(st).allowed_boards(None) >= {"tech", b["board"]}
    st.close()
