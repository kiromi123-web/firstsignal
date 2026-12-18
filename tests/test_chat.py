import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from firstsignal import chat as chatmod
from firstsignal.cluster import cluster
from firstsignal.config import Config
from firstsignal.eventstore import EventStore
from firstsignal.models import RawItem, ScoreBreakdown
from firstsignal.storage import Store
from firstsignal.web.app import create_app

NOW = datetime(2026, 12, 15, 9, tzinfo=timezone.utc)


class FakeEngine:
    name = "fake"

    def __init__(self):
        self.turns = []

    def run(self, m, conv, turn):
        self.turns.append((m["id"], turn))
        return f"回答#{len(self.turns)} via {m['id']}", "想了想"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-k")
    monkeypatch.setenv("FS_LLM_API_KEY", "ferry-k")
    monkeypatch.setenv("FS_CHAT_TOKEN", "s3cret")
    monkeypatch.delenv("FS_CHAT_MODELS", raising=False)
    db = str(tmp_path / "c.db")
    store = Store(db)
    es = EventStore(store)
    ev = cluster([RawItem(source="x", layer="primary", external_id="1", url="https://x.com/a/1",
                          title="AI boxing app made $117k", published_at=NOW, fetched_at=NOW)])[0]
    es.save_events([(ev, ScoreBreakdown(total=61, barrier_type="复刻差", reasons=["证据：收入"]))], "barrier_gap", NOW)
    es.set_llm(ev.id, {"headline_zh": "AI 拳击 App 月入 11.7 万美元", "claim_status": "自述未核实",
                       "bridge_ideas_zh": ["做中文版"]})
    store.close()
    fake = FakeEngine()
    svc = chatmod.ChatService(tmp_path, engine=fake)
    app = create_app(config=Config(db=db), chat_service=svc)
    return TestClient(app), fake, ev


def _sse(text):
    out = []
    for block in text.strip().split("\n\n"):
        ev = next((l[7:] for l in block.splitlines() if l.startswith("event: ")), "")
        data = next((l[6:] for l in block.splitlines() if l.startswith("data: ")), "{}")
        out.append((ev, json.loads(data)))
    return out


def test_models_only_with_keys(env, monkeypatch):
    client, _, _ = env
    info = client.get("/api/chat/models").json()
    assert info["enabled"] and [m["id"] for m in info["models"]] == ["deepseek-flash", "claude-opus"]
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert [m["id"] for m in client.get("/api/chat/models").json()["models"]] == ["claude-opus"]


def test_token_required(env):
    client, fake, _ = env
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 401
    assert client.post("/api/chat", json={"message": "hi"}, headers={"X-Chat-Token": "nope"}).status_code == 401
    assert client.post("/api/chat/verify", headers={"X-Chat-Token": "s3cret"}).json() == {"ok": True}
    assert fake.turns == []


def test_chat_with_event_context_and_model_switch(env):
    client, fake, ev = env
    h = {"X-Chat-Token": "s3cret"}
    r = client.post("/api/chat", headers=h, json={"message": "能做吗？", "model": "deepseek-flash",
                                                 "context": {"kind": "event", "id": ev.id}})
    events = _sse(r.text)
    assert [e for e, _ in events] == ["status", "start", "reasoning", "text", "final", "message", "done"]
    assert events[5][1]["text"] == "回答#1 via deepseek-flash"  # legacy clients
    assert client.get("/static/js/chat.js").headers["cache-control"] == "no-cache"
    assert events[0][1]["context"].startswith("AI 拳击")
    assert events[2][1]["d"] == "想了想" and events[3][1]["d"] == "回答#1 via deepseek-flash"
    assert "<intel-context" in fake.turns[0][1] and "自述未核实" in fake.turns[0][1]
    cid = events[1][1]["conversation_id"]
    client.post("/api/chat", headers=h, json={"message": "风险呢？", "model": "deepseek-flash", "conversation_id": cid,
                                             "context": {"kind": "event", "id": ev.id}})
    assert "<intel-context" not in fake.turns[1][1]
    client.post("/api/chat", headers=h, json={"message": "Opus 怎么看？", "model": "claude-opus", "conversation_id": cid,
                                             "context": {"kind": "event", "id": ev.id}})
    assert fake.turns[2][0] == "claude-opus" and "<intel-context" in fake.turns[2][1]


class FakeStream:
    name = "stream"
    streaming = True

    def __init__(self, chunks):
        self.chunks, self.turns = chunks, []

    async def stream(self, m, conv, turn):
        self.turns.append(turn)
        for c in self.chunks:
            yield c


def test_streaming_engine_events_and_history(env, tmp_path):
    client, _, ev = env
    eng = FakeStream([("reasoning", "先看"), ("reasoning", "门槛"), ("text", "**值得**"), ("text", "做")])
    client.app.state  # app built in fixture; swap engine on a fresh service
    svc = chatmod.ChatService(tmp_path, engine=eng)
    from firstsignal.config import Config
    app2 = create_app(config=Config(db=str(tmp_path / "c.db")), chat_service=svc)
    c2 = TestClient(app2)
    h = {"X-Chat-Token": "s3cret"}
    evs = _sse(c2.post("/api/chat", headers=h, json={"message": "能做吗", "context": {"kind": "event", "id": ev.id}}).text)
    kinds = [e for e, _ in evs]
    assert kinds == ["status", "start", "reasoning", "reasoning", "text", "text", "final", "message", "done"]
    final = evs[-3][1]
    assert final["reasoning_chars"] == 4 and final["model"] == "deepseek-flash"
    conv = svc.convs.get(final["conversation_id"])
    assert conv.messages[-1]["content"] == "**值得**做"
    # switching model with a stateless engine must not resend the same context
    c2.post("/api/chat", headers=h, json={"message": "换个模型", "model": "claude-opus", "conversation_id": conv.id,
                                         "context": {"kind": "event", "id": ev.id}})
    assert "<intel-context" not in eng.turns[1]


def test_stream_engine_parses_both_providers(monkeypatch):
    import asyncio
    import httpx
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("FS_LLM_API_KEY", "k2")
    oa = ('data: {"choices":[{"delta":{"reasoning":"想"}}]}\n\n'
          'data: {"choices":[{"delta":{"content":"答"}}]}\n\ndata: [DONE]\n\n')
    an = ('event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"思"}}\n\n'
          'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"signature_delta","signature":"x"}}\n\n'
          'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"文"}}\n\n')
    seen = {}

    def handler(req):
        body = json.loads(req.content)
        seen[req.url.path] = body
        return httpx.Response(200, text=an if req.url.path.endswith("/messages") else oa)

    eng = chatmod.StreamEngine(transport=httpx.MockTransport(handler))
    conv = chatmod.Conversation(id="c")

    async def collect(mid):
        return [x async for x in eng.stream(chatmod.get_model(mid), conv, "hi")]

    assert asyncio.run(collect("deepseek-flash")) == [("reasoning", "想"), ("text", "答")]
    assert asyncio.run(collect("claude-opus")) == [("reasoning", "思"), ("text", "文")]
    assert seen["/api/v1/chat/completions"]["reasoning"] == {"enabled": True}
    assert seen["/api/v1/chat/completions"]["provider"]["sort"] == "price"
    assert "provider" not in seen["/v1/messages"]  # FerryAI is not OpenRouter
    assert seen["/v1/messages"]["thinking"] == {"type": "adaptive", "display": "summarized"}


def test_board_context_and_limits(env, monkeypatch):
    client, fake, _ = env
    h = {"X-Chat-Token": "s3cret"}
    client.post("/api/chat", headers=h, json={"message": "今天有什么？", "context": {"kind": "board", "board": "tech"}})
    assert "科技应用" in fake.turns[0][1] and "AI 拳击" in fake.turns[0][1]
    assert "按热度" in fake.turns[0][1]  # no sort sent → same default as the feed
    assert client.post("/api/chat", headers=h, json={"message": "x" * 5000}).status_code == 413
    assert client.post("/api/chat", headers=h, json={"message": "  "}).status_code == 400


def test_rate_limit():
    rl = chatmod.RateLimiter(limit=2, window=60)
    assert rl.allow("a") and rl.allow("a") and not rl.allow("a") and rl.allow("b")


def test_transcript_replayed_on_fresh_session():
    conv = chatmod.Conversation(id="c", messages=[{"role": "user", "content": "旧问题"}, {"role": "assistant", "content": "旧回答"}])
    t = chatmod.compose_turn(conv, "claude-opus", "新问题", "", "", new_session=True)
    assert "<earlier-conversation" in t and "旧回答" in t and t.endswith("新问题")


def test_dsh_patch_strips_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("FS_LLM_API_KEY", "k2")
    entries = json.loads(chatmod.dsh_patch(tmp_path / "p.yml").read_text())
    disabled = {e["id"] for e in entries if e.get("disabled")}
    assert {"terminal-bash", "pty", "subprocess", "persistent-bash", "tool-fs"} <= disabled
    assert any(e.get("id") == "sandbox-policy" and e["config"]["mode"] == "read-only" for e in entries)
    routes = next(e for e in entries if "insert" in e)["insert"][0]["config"]["providers"]
    assert routes["openrouter"]["models"][0]["id"] == "deepseek/deepseek-v4.1-flash-1214"
    assert routes["ferryai"]["api"] == "anthropic-messages" and "k2" not in json.dumps(entries)  # keys by env ref only
