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
    assert {b["id"] for b in me["boards"]} == {"tech", "cn", "stocks", "crypto"}
    for path in ("/api/events", "/api/events?board=crypto", "/api/stats", "/api/sources", "/api/policy",
                 "/api/cards", "/api/boards", "/api/follows", "/api/projects", "/api/launch/profile"):
        assert c.get(path).status_code == 200, path


def test_no_login_or_user_admin_routes(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    for path in ("/api/auth/login", "/api/auth/register", "/api/auth/register/code", "/api/auth/reset/code",
                 "/api/auth/reset", "/api/auth/logout", "/api/auth/password", "/api/admin/users", "/api/admin/invites"):
        assert c.post(path, json={}).status_code in (404, 405), path
    for path in ("/api/admin/overview", "/api/admin/chat-logs", "/api/admin/chat-logs/1"):
        assert c.get(path).status_code == 404, path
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


def test_a_database_from_the_first_release_gets_the_pinned_column(tmp_path):
    st = Store(str(tmp_path / "old.db"))
    st.conn.execute("CREATE TABLE user_boards (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,"
                    " name TEXT NOT NULL, description TEXT, keywords_en TEXT NOT NULL DEFAULT '[]',"
                    " keywords_zh TEXT NOT NULL DEFAULT '[]', sources TEXT NOT NULL DEFAULT '[]',"
                    " enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, last_run_at TEXT,"
                    " last_status TEXT, last_count INTEGER)")
    st.conn.execute("INSERT INTO user_boards (user_id, name, created_at) VALUES (0, 'x', 't')")
    for _ in range(2):
        acc = Accounts(st)
    assert acc.conn.execute("SELECT name, pinned FROM user_boards").fetchone()[1] == 0
    st.close()


def test_boards_can_be_pinned_locally(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    b = c.post("/api/admin/boards", json={"name": "机器人", "keywords_zh": "机器人"}).json()
    assert [x["id"] for x in c.get("/api/auth/me").json()["pinned_boards"]] == [b["id"]]
    assert c.post(f"/api/admin/boards/{b['id']}/unpin").json()["pinned"] is False
