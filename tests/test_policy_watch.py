import json
import types
from datetime import timedelta

import httpx
import pytest

from firstsignal import llm
from firstsignal.sources.policy_watch import DEFAULT_PAGES, PolicyWatchSource, html_to_text, only_counters
from firstsignal.storage import Store
from firstsignal.models import utcnow

V1 = """<html><head><style>p{}</style><script>var x=1</script></head><body>
<h1>Supported countries</h1><ul><li>United States</li><li>Japan</li></ul></body></html>"""
V2 = """<html><body><h1>Supported countries</h1><ul><li>United States</li><li>Japan</li></ul>
<p>Effective date: 2026-12-20. Entities that are Chinese-controlled are an unsupported region.</p>
</body></html>"""


def make(pages_html: list[str], store: Store):
    state = {"i": 0}

    def handler(req: httpx.Request):
        return httpx.Response(200, text=pages_html[min(state["i"], len(pages_html) - 1)])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    src = PolicyWatchSource({"pages": [{"name": "Anthropic Countries", "url": "https://p.test/c"}]},
                            client=client, store=store)
    return src, state


def test_html_to_text_strips_scripts():
    t = html_to_text(V1)
    assert "var x" not in t and "p{}" not in t
    assert t.splitlines() == ["Supported countries", "United States", "Japan"]


def test_emits_only_on_change():
    store = Store()
    src, state = make([V1, V1, V2], store)
    assert src.fetch(utcnow()) == []          # baseline
    state["i"] = 1
    assert src.fetch(utcnow()) == []          # unchanged
    state["i"] = 2
    items = src.fetch(utcnow())
    assert len(items) == 1
    it = items[0]
    assert it.layer == "fact" and it.source == "policy_watch"
    assert "Chinese-controlled" in it.text and it.text.startswith("+")
    hits = it.metrics["keyword_hits"]
    assert {"effective date", "chinese-controlled", "unsupported region"} <= set(hits)
    assert src.fetch(utcnow()) == []          # same content again → no new item


NAV = V1.replace("<h1>", "<nav>Docs</nav><h1>")                      # a menu item appears
PRICE_A = "<html><body><h1>Pricing</h1><p>gpt-x</p><p>$8.00</p><p>Updated: 16 days ago</p></body></html>"
PRICE_B = PRICE_A.replace("$8.00", "$12.00")
NOISE = {"substantive": False, "kind": "噪音", "title_zh": "", "what_zh": "只是导航多了一项", "impact_zh": "",
         "confidence": "高", "quote": ""}
REAL = {"substantive": True, "kind": "价格", "title_zh": "gpt-x 单价上调", "what_zh": "gpt-x 从 $8.00 变成 $12.00。",
        "impact_zh": "调用成本上升。", "confidence": "高", "quote": "$12.00"}


@pytest.fixture
def model(monkeypatch):
    """A configured LLM whose replies come from `model.replies` (a dict or an Exception per call)."""
    for k, v in (("FS_LLM_BASE_URL", "https://llm.test/v1"), ("FS_LLM_API_KEY", "k"), ("FS_LLM_MODEL", "m")):
        monkeypatch.setenv(k, v)
    state = types.SimpleNamespace(replies=[], prompts=[])

    def fake_call(user, client=None, system=None, max_tokens=0, model=None):
        state.prompts.append(user)
        reply = state.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(llm, "_call", fake_call)
    return state


def test_model_reads_the_change_noise_is_dropped_real_change_becomes_a_chinese_item(model):
    store = Store()
    src, state = make([PRICE_A, PRICE_A.replace("<h1>", "<nav>Docs</nav><h1>"), PRICE_B], store)
    since = utcnow()
    assert src.fetch(since) == [] and model.prompts == []    # baseline: nothing to read
    state["i"], model.replies = 1, [NOISE]
    assert src.fetch(since) == []                            # a menu item: read, judged noise, no item
    state["i"], model.replies = 2, [REAL]
    (it,) = src.fetch(since)
    assert it.title == "gpt-x 单价上调" and "从 $8.00 变成 $12.00" in it.text and "对国内使用者：调用成本上升。" in it.text
    assert it.metrics["reader"] == "llm" and it.metrics["change_kind"] == "价格" and "+$12.00" in it.metrics["diff"]
    assert " gpt-x" in model.prompts[-1] and "-$8.00" in model.prompts[-1]   # context line: which model the price belongs to
    assert src.fetch(since) == [] and model.replies == []    # verdicts are stored: nothing is read twice
    reads = src.snapshots.reads("https://p.test/c")
    assert [r["substantive"] for r in reads] == [True, False]


def test_failed_read_is_retried_next_run_and_unusable_replies_do_not_emit(model):
    store = Store()
    src, state = make([PRICE_A, PRICE_B], store)
    since = utcnow()
    src.fetch(since)
    state["i"], model.replies = 1, [RuntimeError("503")]
    assert src.fetch(since) == []                            # the call failed: no verdict stored
    model.replies = ["not json"]
    assert src.fetch(since) == []                            # garbage reply: still no verdict
    model.replies = [REAL]
    assert len(src.fetch(since)) == 1                        # same change, read again and reported
    assert len(model.prompts) == 3


def test_a_claimed_change_must_quote_a_line_that_is_in_the_diff(model):
    store = Store()
    src, state = make([PRICE_A, PRICE_B], store)
    since = utcnow()
    src.fetch(since)
    state["i"], model.replies = 1, [REAL | {"quote": "now $99 per month"}]
    assert src.fetch(since) == []
    (r,) = src.snapshots.reads("https://p.test/c")
    assert r["substantive"] is False and r["demoted"] and r["quote_ok"] is False


def test_counter_churn_and_flip_flops_cost_no_model_call(model):
    store = Store()
    a = "<p>Regions</p><p>Japan</p><p>13633460995509499115</p>"
    src, state = make([a, a.replace("13633460995509499115", "9216089052524337564")], store)
    since = utcnow()
    src.fetch(since)
    state["i"] = 1
    assert src.fetch(since) == [] and model.prompts == []
    assert store.conn.execute("SELECT COUNT(*) FROM page_snapshots").fetchone()[0] == 1   # not even a snapshot
    assert only_counters(["-13633460995509499115", "+9216089052524337564"]) and not only_counters(["-$8.00", "+$9.00"])
    # A → B → A: the page went back to a text it showed before; only the first switch is read
    src2, st2 = make([PRICE_A, PRICE_B, PRICE_A], Store())
    src2.fetch(since)
    st2["i"], model.replies = 1, [REAL]
    assert len(src2.fetch(since)) == 1
    st2["i"] = 2
    assert src2.fetch(since) == [] and len(model.prompts) == 1


def test_changes_saved_before_the_reader_existed_are_read_once_within_the_window(model):
    store = Store()
    src, _ = make([PRICE_B], store)
    now = utcnow()
    src.snapshots.save("https://p.test/c", html_to_text(PRICE_A), now - timedelta(hours=80))
    src.snapshots.save("https://p.test/c", html_to_text(NAV), now - timedelta(hours=60))       # older than the window
    src.snapshots.save("https://p.test/c", html_to_text(PRICE_B), now - timedelta(hours=5))
    model.replies = [REAL]
    (it,) = src.fetch(now - timedelta(hours=48))
    assert abs((it.published_at - (now - timedelta(hours=5))).total_seconds()) < 1   # dated when the page changed
    assert len(model.prompts) == 1


def test_default_pages_configured():
    urls = [p["url"] for p in DEFAULT_PAGES]
    assert len(urls) >= 6 and all(u.startswith("https://") for u in urls)
