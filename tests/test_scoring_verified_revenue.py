"""Provider-verified revenue (TrustMRR) in the rubric: too little money costs points, a take-off is read from the
numbers, a large sum earns nothing extra, and self-reported sums are left alone."""

import json

from firstsignal import llm
from firstsignal.models import RawItem, ScoreBreakdown

CHECKS = dict(kind="独立产品赚钱", paid="已核实", stage="不知道", traction="不知道", copyable="能照做", novelty="新玩法",
              heat="冷", gap="B 没人做", cn_supply="有一些", red_line="否", strength=5)
OK = {"paid_quote_ok": True, "stage_quote_ok": False}


def item(usd, founded=None, growth=0.0, source="trustmrr"):
    return RawItem(source=source, layer="money", external_id="x", url="https://t.example/x", title="X", published_at="2026-12-22T16:00:00+00:00",
                   metrics={"revenue_30d": usd, "founded": founded, "growth_30d": growth})


def score(*a, **kw):
    return llm.rubric_score(CHECKS, {**OK, **llm.verified_revenue([item(*a, **kw)])})


def test_small_verified_revenue_costs_points_and_large_earns_none():
    plain = llm.rubric_score(CHECKS, OK)[0]
    assert score(120)[0] == plain - 10 and score(199.9)[0] == plain - 10
    assert score(200)[0] == plain - 6 and score(499)[0] == plain - 6
    assert score(500)[0] == plain and score(90_000)[0] == plain


def test_take_off_is_read_from_the_numbers():
    plain = llm.rubric_score(CHECKS, OK)[0]
    assert score(3002, founded="2026-11-09")[0] == plain + 10          # launched six weeks ago
    assert score(7819, founded="2024-11-15", growth=250.0)[0] == plain + 10
    assert score(7819, founded="2024-11-15", growth=12.0)[0] == plain   # old and flat
    assert score(735, founded="2026-11-16", growth=146930.0)[0] == plain  # growth from nothing to $735 is not one
    assert score(3002, founded="soon")[0] == plain                      # an unreadable date claims nothing


def test_other_sources_and_other_kinds_are_untouched():
    assert llm.verified_revenue([item(120, source="x")]) == {}
    tool = {**CHECKS, "kind": "新工具无收入", "paid": "无"}
    assert llm.rubric_score(tool, {**OK, "usd_30d": 120.0}) == llm.rubric_score(tool, OK)
    stored = json.loads(item(120).model_dump_json())
    assert llm.verified_revenue([stored]) == llm.verified_revenue([item(120)])


def test_the_card_says_why():
    ctx = {**OK, **llm.verified_revenue([item(120)])}
    s, parts = llm.rubric_score(CHECKS, ctx)
    bd = ScoreBreakdown(components={}, total=50.0, reasons=[])
    llm.blend(bd, {"opportunity_score": s, "score_parts": parts, "ctx": ctx, "checks": CHECKS})
    assert any("$120（-10）" in r for r in bd.reasons)
