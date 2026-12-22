"""Judge calls: parallel fan-out, retries on rate limits, OpenRouter request fields."""

import json
import threading
import time

import httpx
import pytest

from firstsignal import llm


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("FS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("FS_LLM_API_KEY", "k")
    monkeypatch.setenv("FS_LLM_MODEL", "deepseek/x")
    monkeypatch.setenv("FS_LLM_FORMAT", "openai")
    monkeypatch.delenv("FS_LLM_REASONING", raising=False)
    monkeypatch.delenv("FS_OPENROUTER_PROVIDER", raising=False)
    monkeypatch.setattr(llm, "RETRY_WAIT", 0)


def _ok(text="hi"):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def test_pmap_runs_in_parallel_and_keeps_order(monkeypatch):
    monkeypatch.setenv("FS_LLM_CONCURRENCY", "8")
    live, peak, lock = [0], [0], threading.Lock()

    def work(x):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        with lock:
            live[0] -= 1
        return x * 2

    t0 = time.time()
    assert llm.pmap(work, range(16)) == [x * 2 for x in range(16)]
    assert peak[0] == 8 and time.time() - t0 < 0.5  # 16 × 50 ms sequentially would be 0.8 s
    assert llm.pmap(work, []) == []


def test_openrouter_request_disables_reasoning_and_sets_provider(env, monkeypatch):
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return _ok()

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert llm._call("u", client, system="s") == "hi"
    assert seen["reasoning"] == {"enabled": False} and seen["provider"]["sort"] == "price"
    assert seen["max_tokens"] == llm.JUDGE_MAX_TOKENS
    monkeypatch.setenv("FS_LLM_REASONING", "on")
    seen.clear()
    llm._call("u", client, system="s")
    assert "reasoning" not in seen and "provider" in seen
    monkeypatch.setenv("FS_LLM_BASE_URL", "https://api.deepseek.com/v1")  # other vendors get no OpenRouter fields
    seen.clear()
    llm._call("u", client, system="s")
    assert "reasoning" not in seen and "provider" not in seen


def test_retries_rate_limit_then_succeeds(env):
    n = [0]

    def handler(req):
        n[0] += 1
        if n[0] == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": "slow down"})
        if n[0] == 2:
            return httpx.Response(200, json={"error": {"message": "upstream busy", "code": 502}})  # OpenRouter-style
        return _ok("done")

    assert llm._call("u", httpx.Client(transport=httpx.MockTransport(handler)), system="s") == "done"
    assert n[0] == 3


def test_gives_up_after_retries_and_does_not_retry_client_errors(env, monkeypatch):
    monkeypatch.setenv("FS_LLM_RETRIES", "2")
    n = [0]

    def always(code):
        def handler(req):
            n[0] += 1
            return httpx.Response(code)
        return httpx.Client(transport=httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        llm._call("u", always(429), system="s")
    assert n[0] == 3  # first try + 2 retries
    n[0] = 0
    with pytest.raises(httpx.HTTPStatusError):
        llm._call("u", always(401), system="s")
    assert n[0] == 1


def test_cn_board_prompt_and_per_board_verdict_version():
    from firstsignal import markets
    assert "参考判例" in markets.SYSTEMS["cn"] and markets.SYSTEMS["cn"].endswith("\n")
    assert markets.verdict_version("cn") == 5 and markets.verdict_version("stocks") == markets.MARKET_VERSION
    old = {"_v": 2, "_n_items": 1}
    assert markets._fresh(old, 1, "stocks") and not markets._fresh(old, 1, "cn")  # cn verdicts get re-judged
    assert not markets._fresh({"_v": 3, "_n_items": 1}, 1, "cn") and markets._fresh({"_v": 5, "_n_items": 1}, 1, "cn")


def test_system_prompt_ships_and_checks_are_kept():
    assert "checks" in llm.SYSTEM and "strength" in llm.SYSTEM and "独立产品赚钱" in llm.SYSTEM and len(llm.SYSTEM) > 3000
    out = llm._parse('{"checks": {"paid": "自述", "red_line": "否"}, "opportunity_score": 52, "barrier_type": "复刻差", '
                     '"one_liner_zh": "a", "barrier_desc_zh": "b", "bridge_ideas_zh": ["c"], "risk_zh": "d"}')
    assert out["checks"] == {"paid": "自述", "red_line": "否"} and out["opportunity_score"] == 52
    # a stray ASCII quote inside Chinese text no longer throws the verdict away
    out = llm._parse('{"opportunity_score": 40, "one_liner_zh": "他说"能赚钱"但没证据", "barrier_desc_zh": "b", '
                     '"bridge_ideas_zh": ["c"], "risk_zh": "d"}')
    assert out and out["opportunity_score"] == 40
