"""Hot repos: a repo older than the surge watch that takes off (the trending page + the star pool)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from firstsignal import pipeline
from firstsignal.cluster import cluster, item_key
from firstsignal.config import Config
from firstsignal.lens import Lens
from firstsignal.normalize import canonical_key, jaccard, title_tokens
from firstsignal.sources import REGISTRY, SourceSkipped
from firstsignal.sources._http import USER_AGENT, has_cjk
from firstsignal.sources.github import HotRule, hot_item, snapshot_stars, star_rate
from firstsignal.sources.github_trending import STATE_KEY, TrendingLayoutError, parse_trending
from firstsignal.storage import Store

FIX = Path(__file__).parent / "fixtures"
WEEKLY = (FIX / "github_trending_weekly.html").read_text(encoding="utf-8")
DAILY = (FIX / "github_trending_daily.html").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 21, 5, 20, tzinfo=timezone.utc)

# the API's view of the repos on the two fixture pages (2026-12-21)
API_REPOS = {
    "stablyai/orca": (199774, "2026-03-17T03:28:57Z", "https://orca.dev", ["ade", "ai-agents", "claude-code", "codex"],
                      "Orca lets you run a fleet of bots with your own subscription (e.g. Claude Code, Grok, Agy, Codex)."),
    "BitterSecurity/Decepticon": (21232, "2025-06-06T10:00:00Z", "https://decepticon.red", ["agent"], "Autonomous Hacking Agent for Red Team"),
    "Ray-lea/Argus": (29681, "2026-10-12T08:00:00Z", "https://argustask.com", ["rust"], "现代 Windows 任务管理器 · A modern task manager for Windows"),
    # 274,951 stars in 516 days = 533 a day; 3,706 this week = 529 a day: cruising, not taking off
    "NousResearch/hermes-agent": (274951, "2025-07-22T00:00:00Z", "", [], "The agent that grows with you"),
    "google/GNM": (4665, "2026-03-23T00:00:00Z", "https://google.github.io/GNM/", ["gnm"], "An open ecosystem of parametric human models"),
    "ag-ui-protocol/ag-ui": (23475, "2025-05-07T00:00:00Z", "", [], "AG-UI: the Agent-User Interaction Protocol."),
}


def api_repo(name, stars=None, created=None):
    s, c, home, topics, desc = API_REPOS.get(name, (stars, created, "", [], "a repo"))
    return {"full_name": name, "html_url": f"https://github.com/{name}", "description": desc,
            "stargazers_count": stars if stars is not None else s, "forks_count": 7, "language": "Python",
            "created_at": created or c, "homepage": home, "topics": topics, "owner": {"login": name.split("/")[0]}}


class GitHub:
    """Fake github.com + api.github.com; records every request."""

    def __init__(self, weekly=WEEKLY, daily=DAILY, page_status=200, pool=None, pool_status=200, new=()):
        self.pages = {"weekly": weekly, "daily": daily}
        self.page_status, self.pool, self.pool_status, self.new = page_status, pool or [], pool_status, list(new)
        self.calls: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if req.url.host == "github.com":
            return httpx.Response(self.page_status, text=self.pages[req.url.params["since"]])
        q = req.url.params.get("q", "")
        if req.url.path == "/search/repositories" and q.startswith("repo:"):
            names = [t[5:] for t in q.split() if t.startswith("repo:")]
            return httpx.Response(200, json={"items": [api_repo(n) for n in names if n in API_REPOS]})
        if req.url.path == "/search/repositories" and "pushed:>" in q:
            return httpx.Response(self.pool_status, json={"items": self.pool if not q.startswith("topic:") else []})
        if req.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": self.new})
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def hosts(self) -> list[str]:
        return [f"{r.url.host}{r.url.path}" for r in self.calls]


def trending(gh, store, token="t", now=NOW, **cfg):
    src = REGISTRY["github_trending"](cfg, client=gh.client(), token=token, store=store)
    src.clock = lambda: now
    return src


def stored(store):
    return {r[0]: r for r in store.conn.execute("SELECT external_id, published_at, title FROM raw_items WHERE source='github'")}


# ── the page parser ──

def test_parses_the_real_page():
    rows = parse_trending(WEEKLY, "weekly")
    assert [(r["full_name"], r["rank"], r["stars"], r["forks"], r["gain"]) for r in rows] == [
        ("BitterSecurity/Decepticon", 1, 21230, 3574, 9491), ("Ray-lea/Argus", 2, 29677, 992, 11319),
        ("NousResearch/hermes-agent", 3, 274951, 62855, 3706), ("stablyai/orca", 4, 199770, 12945, 19558)]
    assert rows[1]["description"].startswith("现代 Windows 任务管理器 · A modern task manager") and rows[1]["language"] == "Rust"
    assert rows[3]["description"].startswith("Orca lets you run a fleet of bots")
    assert [(r["full_name"], r["gain"]) for r in parse_trending(DAILY, "daily")] == [("google/GNM", 1240), ("ag-ui-protocol/ag-ui", 57)]


@pytest.mark.parametrize("page, why", [
    (WEEKLY.replace("<article", "<li").replace("</article>", "</li>"), "没有仓库列表"),  # rows are no longer <article>
    (WEEKLY.replace("/stargazers", "/stars"), "4 个条目里只读懂了 0 个"),  # the star link moved
    (WEEKLY.replace("stars this week", "★ / 7d"), "4 个条目里只读懂了 0 个"),  # the gain is worded differently
    (WEEKLY.replace("<h2", "<h3").replace("</h2>", "</h3>"), "4 个条目里只读懂了 0 个"),  # the name heading changed
    ("<html><body>Please sign in to continue</body></html>", "没有仓库列表"),
    ("", "没有仓库列表"),
])
def test_a_changed_layout_is_refused_not_guessed(page, why):
    with pytest.raises(TrendingLayoutError, match=why):
        parse_trending(page, "weekly")


def test_the_weekly_page_is_not_read_as_daily():
    with pytest.raises(TrendingLayoutError):  # "19,558 stars this week" taken for a day's gain would be garbage
        parse_trending(WEEKLY, "daily")


def test_rows_that_do_not_add_up_are_dropped_and_an_empty_list_is_not_an_error():
    odd = WEEKLY.replace("19,558 stars this week", "1,999,558 stars this week")  # more than the repo has
    assert [r["full_name"] for r in parse_trending(odd, "weekly")] == [
        "BitterSecurity/Decepticon", "Ray-lea/Argus", "NousResearch/hermes-agent"]
    one_bad = WEEKLY.replace('href="/Ray-lea/Argus/stargazers"', 'href="/Ray-lea/Argus/watchers"')
    assert len(parse_trending(one_bad, "weekly")) == 3
    empty = "<html><body><h3>It looks like we don’t have any trending repositories for your choices.</h3></body></html>"
    assert parse_trending(empty, "weekly") == []


# ── the trending source ──

def test_old_repos_that_take_off_become_items(tmp_path):
    store, gh = Store(str(tmp_path / "t.db")), GitHub()
    items = {i.external_id: i for i in trending(gh, store).fetch(NOW - timedelta(hours=48))}
    # hermes-agent gains what it always gained, ag-ui 57 stars today: neither is taking off
    assert set(items) == {f"{n}#hot-20261221" for n in ("stablyai/orca", "BitterSecurity/Decepticon", "Ray-lea/Argus", "google/GNM")}
    orca = items["stablyai/orca#hot-20261221"]
    assert orca.source == "github" and orca.url == "https://github.com/stablyai/orca"
    assert canonical_key(orca.url) == item_key(orca) == "gh:stablyai/orca"
    assert orca.published_at == NOW  # dated when it was flagged, not 2026-03-17: it is in the scan window
    m = orca.metrics
    assert m["hot"] and m["stars"] == 199774 and m["stars_week"] == 19558 and m["trending"] == {"weekly": 4}
    assert m["stars_per_day"] == pytest.approx(19558 / 7, abs=0.1) and 700 < m["stars_per_day_avg"] < 730
    assert m["homepage"] == "https://orca.dev" and "codex" in m["topics"] and m["created_at"].startswith("2026-03-17")
    assert has_cjk(orca.title) and "stablyai/orca" in orca.title and "19,558" in orca.title
    assert orca.text.startswith("Orca lets you run a fleet of bots") and "建仓于 2026-03-17" in orca.text and "orca.dev" in orca.text
    assert items["google/GNM#hot-20261221"].metrics["stars_today"] == 1240
    # two page fetches under our own name, one API call for all four repos
    pages = [r for r in gh.calls if r.url.host == "github.com"]
    assert [r.url.params["since"] for r in pages] == ["daily", "weekly"]
    assert all(r.headers["user-agent"] == USER_AGENT and "FirstSignal" in USER_AGENT for r in pages)
    lookups = [r for r in gh.calls if r.url.path == "/search/repositories"]
    assert len(lookups) == 1 and lookups[0].url.params["q"].count("repo:") == 5  # hermes-agent is fast enough to ask about
    assert lookups[0].headers["authorization"] == "Bearer t"
    # a star history of our own for everything listed
    assert store.conn.execute("SELECT COUNT(DISTINCT key) FROM metric_snapshots WHERE metric='stars'").fetchone()[0] == 6


def test_the_page_is_fetched_at_most_once_every_three_hours(tmp_path):
    store, gh = Store(str(tmp_path / "t.db")), GitHub()
    assert trending(gh, store).fetch(NOW)
    n = len(gh.calls)
    for later in (timedelta(minutes=1), timedelta(hours=1), timedelta(hours=2, minutes=59, seconds=59)):
        assert trending(gh, store, now=NOW + later).fetch(NOW) == [] and len(gh.calls) == n
    assert trending(gh, store, now=NOW + timedelta(hours=3)).fetch(NOW)
    assert len([r for r in gh.calls if r.url.host == "github.com"]) == 4
    assert store.conn.execute("SELECT COUNT(*) FROM metric_snapshots WHERE key=? AND metric='ts'", (STATE_KEY,)).fetchone()[0] == 2


def test_a_layout_change_skips_the_source_with_a_reason_and_the_scan_goes_on(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    gh = GitHub(weekly=WEEKLY.replace("/stargazers", "/stars"))
    src = trending(gh, store)
    with pytest.raises(SourceSkipped, match="页面结构变了（weekly：4 个条目里只读懂了 0 个）"):
        src.fetch(NOW)
    # through the pipeline: recorded, nothing stored, the next source still runs
    store2 = Store(str(tmp_path / "t2.db"))
    counts, skipped = pipeline.fetch_all(Config(), store2, NOW, sources=[
        trending(gh, store2), REGISTRY["github"]({}, client=GitHub(new=[api_repo("new/tool", 80, "2026-12-20T00:00:00Z")]).client(),
                                                 token="", store=store2)])
    assert "页面结构变了" in skipped["github_trending"] and counts == {"github": 1}
    assert list(stored(store2)) == ["new/tool"]  # no hot item, not even from the daily page that did parse
    # and the broken page is not asked again an hour later
    before = len(gh.calls)
    assert trending(gh, store2, now=NOW + timedelta(hours=1)).fetch(NOW) == [] and len(gh.calls) == before


def test_an_http_error_skips_the_source(tmp_path):
    with pytest.raises(SourceSkipped, match="HTTP 429"):
        trending(GitHub(page_status=429), Store(str(tmp_path / "t.db"))).fetch(NOW)
    with pytest.raises(SourceSkipped, match="需要数据库"):  # nowhere to remember the last fetch: no fetch at all
        REGISTRY["github_trending"]({}, client=GitHub().client(), token="t").fetch(NOW)


def test_without_a_token_no_api_call_is_made(tmp_path):
    store, gh = Store(str(tmp_path / "t.db")), GitHub()
    # the store knows one of them as a young repo (the new-repo search holds it): that one is the surge watch's
    young = REGISTRY["github"]({}, token="")._to_item(api_repo("Ray-lea/Argus", 29000, (NOW - timedelta(days=5)).isoformat()))
    store.upsert_items([young])
    items = {i.external_id.split("#")[0]: i for i in trending(gh, store, token="").fetch(NOW)}
    assert {r.url.host for r in gh.calls} == {"github.com"} and len(gh.calls) == 2
    # age unknown: the rate alone decides, so the cruising hermes-agent is in as well; 57 stars today is still out
    assert set(items) == {"stablyai/orca", "BitterSecurity/Decepticon", "NousResearch/hermes-agent", "google/GNM"}
    orca = items["stablyai/orca"]
    assert "created_at" not in orca.metrics and "建仓于" not in orca.text and item_key(orca) == "gh:stablyai/orca"
    assert orca.metrics["stars"] == 199770 and orca.metrics["stars_per_day"] == pytest.approx(2794, abs=1)


def test_thresholds_are_config(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    got = trending(GitHub(), store, hot_min_per_day=1500, hot_accel=3).fetch(NOW)
    assert {i.external_id.split("#")[0] for i in got} == {"stablyai/orca", "Ray-lea/Argus"}  # 2,794 and 1,617 a day
    store2 = Store(str(tmp_path / "t2.db"))
    assert len(trending(GitHub(), store2, periods=["daily"], every_hours=1).fetch(NOW)) == 1  # GNM only
    assert trending(GitHub(), store2, now=NOW + timedelta(hours=1), periods=["daily"], every_hours=1).fetch(NOW)


# ── one item per repo per week, one event for as long as it stays hot ──

def test_a_repo_that_stays_hot_keeps_one_item_for_a_week_and_one_event(tmp_path):
    store, gh = Store(str(tmp_path / "t.db")), GitHub()
    seen = []
    for day in range(0, 9):
        now = NOW + timedelta(days=day)
        store.upsert_items(trending(gh, store, now=now).fetch(now))
        seen.append(sorted(e for e in stored(store) if e.startswith("stablyai/orca")))
    assert seen[0] == seen[6] == ["stablyai/orca#hot-20261221"]  # days 0-6: the same row, refreshed in place
    assert stored(store)["stablyai/orca#hot-20261221"][1].startswith("2026-12-21T05:20")  # published_at never moved
    assert seen[7] == seen[8] == ["stablyai/orca#hot-20261221", "stablyai/orca#hot-20261228"]  # day 7: one more
    items = [i for i in store.items() if i.external_id.startswith("stablyai/orca")]
    events = cluster(items)
    assert len(events) == 1 and events[0].canonical_key == "gh:stablyai/orca" and len(events[0].items) == 2


def test_hot_items_of_different_repos_do_not_merge(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    items = trending(GitHub(), store).fetch(NOW)
    assert len(cluster(items)) == len(items) == 4
    titles = [title_tokens(i.title) for i in items]
    assert max(jaccard(a, b) for i, a in enumerate(titles) for b in titles[i + 1:]) < 0.5  # cluster merges at 0.6
    # the worst case for our wording: same owner, no description, both figures
    bare = [hot_item(store, REGISTRY["github"]({}, token="")._to_item(dict(api_repo(n, 9000, "2025-01-01T00:00:00Z"), description=None)),
                     "trending", {"trending_7d": week / 7, "trending_24h": float(day)}, NOW, HotRule(), None,
                     {"stars_week": week, "stars_today": day}) for n, week, day in (("google/aaa", 6300, 800), ("google/bbb", 2100, 450))]
    assert len(cluster(bare)) == 2 and jaccard(title_tokens(bare[0].title), title_tokens(bare[1].title)) < 0.5


# ── the star pool (GitHubSource, token only) ──

def pool_source(gh, store, now, **cfg):
    src = REGISTRY["github"]({"topics": ["ai-agents"], **cfg}, client=gh.client(), token="t", store=store)
    src.clock = lambda: now
    return src


def test_the_pool_knows_a_rate_from_the_second_day_on(tmp_path):
    store = Store(str(tmp_path / "p.db"))
    young = (NOW - timedelta(days=6)).isoformat()
    day1 = [api_repo("stablyai/orca", 190000), api_repo("old/giant", 300000, "2015-01-01T00:00:00Z"),
            api_repo("new/rocket", 30000, young)]
    gh = GitHub(pool=day1)
    assert pool_source(gh, store, NOW).fetch(NOW - timedelta(hours=48)) == []  # first run: snapshots only
    qs = [r.url.params["q"] for r in gh.calls if "pushed:>" in r.url.params.get("q", "")]
    assert qs == ["stars:>20000 pushed:>2026-12-14", "topic:ai-agents stars:>1000 pushed:>2026-12-14"]
    assert all(r.url.params["sort"] == "stars" and r.url.params["per_page"] == "100" for r in gh.calls if "pushed:>" in r.url.params.get("q", ""))
    # an hour later +400 stars: 9,600 a day if you believe one hour — the rate is not trusted yet
    gh.pool = [api_repo("stablyai/orca", 190400), day1[1], day1[2]]
    assert pool_source(gh, store, NOW + timedelta(hours=1)).fetch(NOW) == []
    assert star_rate(store, "gh:stablyai/orca", 24, NOW + timedelta(hours=1), 12) is None
    # next day: orca +9,000 (lifetime average ~680 a day), the giant +120, the six-day-old rocket +20,000
    gh.pool = [api_repo("stablyai/orca", 199000), api_repo("old/giant", 300120, "2015-01-01T00:00:00Z"),
               api_repo("new/rocket", 50000, young)]
    tomorrow = NOW + timedelta(hours=24)
    hot = pool_source(gh, store, tomorrow).fetch(tomorrow - timedelta(hours=48))
    assert [i.external_id for i in hot] == ["stablyai/orca#hot-20261222"]  # the rocket is the surge watch's, not ours
    m = hot[0].metrics
    assert m["rates"]["pool_24h"] == pytest.approx(9000, rel=0.01) and m["stars_per_day"] == pytest.approx(9000, rel=0.01)
    assert hot[0].published_at == tomorrow and item_key(hot[0]) == "gh:stablyai/orca" and "日均约 +9,000" in hot[0].title
    assert store.conn.execute("SELECT COUNT(*) FROM metric_snapshots WHERE metric='created'").fetchone()[0] == 3  # once each


def test_both_signals_share_one_item(tmp_path):
    store, gh = Store(str(tmp_path / "p.db")), GitHub(pool=[api_repo("stablyai/orca", 199774)])
    store.upsert_items(trending(gh, store).fetch(NOW))  # the trending page flags it first
    pool_source(gh, store, NOW).fetch(NOW)
    gh.pool = [api_repo("stablyai/orca", 208774)]
    later = NOW + timedelta(hours=24)
    hot = pool_source(gh, store, later).fetch(later)
    assert [i.external_id for i in hot] == ["stablyai/orca#hot-20261221"] and hot[0].published_at == NOW
    m = hot[0].metrics  # the page's figures stay next to the pool's
    assert m["stars_week"] == 19558 and m["trending"] == {"weekly": 4} and set(m["rates"]) >= {"trending_7d", "pool_24h"}
    assert m["stars"] == 208774 and m["stars_per_day"] == pytest.approx(9000, rel=0.01)
    assert "周涨 19,558 星" in hot[0].title and "日均约 +9,0" in hot[0].title


def test_a_failing_pool_does_not_cost_the_run_its_new_repos(tmp_path):
    store = Store(str(tmp_path / "p.db"))
    gh = GitHub(pool_status=500, new=[api_repo("new/tool", 80, (NOW - timedelta(hours=5)).isoformat())])
    assert [i.external_id for i in pool_source(gh, store, NOW).fetch(NOW - timedelta(hours=48))] == ["new/tool"]
    off = GitHub(new=[])
    pool_source(off, store, NOW, pool=False).fetch(NOW)
    assert not [r for r in off.calls if "pushed:>" in r.url.params.get("q", "")]


# ── what the rest of the pipeline makes of a hot item ──

def test_a_nine_month_old_repo_is_not_scored_as_stale(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    items = trending(GitHub(), store).fetch(NOW)
    store.upsert_items(items)
    snapshot_stars(store, items)  # the pipeline calls this after every fetch: hot items add no second snapshot
    assert store.conn.execute("SELECT COUNT(*) FROM metric_snapshots WHERE key='gh:stablyai/orca' AND metric='stars'").fetchone()[0] == 1
    ev = next(e for e in cluster(store.items(since=NOW - timedelta(hours=48))) if e.canonical_key == "gh:stablyai/orca")
    bd = Lens.load().score(ev, store=store, now=NOW + timedelta(hours=1))
    assert bd.components["freshness"] >= 15  # counted from the day it took off, not from 2026-03-17
    assert bd.components["velocity"] == 15 and any("2794 star/天" in r for r in bd.reasons)
    assert bd.total >= 25  # the judge floor (FS_LLM_FLOOR)
