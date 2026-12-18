from datetime import datetime, timedelta, timezone

from firstsignal import digest
from firstsignal.cluster import cluster
from firstsignal.lens import Lens
from firstsignal.models import RawItem, ScoreBreakdown
from firstsignal.storage import Store

NOW = datetime(2026, 12, 14, 2, tzinfo=timezone.utc)  # 10:00 Beijing


def _ev(title, text="", source="x", **metrics):
    it = RawItem(source=source, layer="primary", external_id=title[:20], url=f"https://e.test/{abs(hash(title))}",
                 title=title, text=text, published_at=NOW, fetched_at=NOW, metrics=metrics)
    return cluster([it])[0]


def test_copy_gap_type_and_points():
    bd = Lens.load().score(_ev("My AI boxing app made $117k in 28 days"), now=NOW)
    assert bd.barrier_type == "复刻差" and bd.components["barrier"] > 0
    assert "no_gap_signal" not in bd.penalties
    zh = Lens.load().score(_ev("我的 AI 拳击 App 28 天赚了 $117k"), now=NOW)
    assert zh.barrier_type != "复刻差"  # already Chinese content → not a copy gap


def test_x_engagement_counts_as_velocity():
    quiet = Lens.load().score(_ev("Hit $12k MRR", likes=3), now=NOW)
    loud = Lens.load().score(_ev("Hit $12k MRR!", likes=880, retweets=25), now=NOW)
    assert loud.components["velocity"] > quiet.components["velocity"]
    assert any("X 880 赞" in r for r in loud.reasons)


class Collect:
    name = "collect"

    def __init__(self):
        self.sent = []

    def send(self, card, title=""):
        self.sent.append(card)
        return True


def test_digest_once_per_day_and_no_repeats(tmp_path):
    store, sink = Store(str(tmp_path / "d.db")), Collect()
    evs = [(_ev(f"thing {i}"), ScoreBreakdown(total=t)) for i, t in enumerate([72, 55, 51, 40])]
    extras = {evs[1][0].id: {"headline_zh": "某工具月入 5 万", "claim_status": "自述未核实"}}
    assert digest.maybe_send(evs, extras, store, [sink], 50, 60, NOW - timedelta(hours=3), False) == 0  # 07:00 BJT
    assert digest.maybe_send(evs, extras, store, [sink], 50, 60, NOW, False) == 2
    md = sink.sent[0].markdown
    assert "某工具月入 5 万" in md and "⚠️自述未核实" in md and "thing 0" not in md and "thing 3" not in md
    assert digest.maybe_send(evs, extras, store, [sink], 50, 60, NOW + timedelta(hours=2), False) == 0  # same day
    assert digest.maybe_send(evs, extras, store, [sink], 50, 60, NOW + timedelta(days=1), False) == 0  # no repeats
