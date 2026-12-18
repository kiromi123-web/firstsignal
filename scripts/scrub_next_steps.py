"""One-off: take made-up prices out of the stored 「下一步」 (events.llm_json → bridge_ideas_zh, the same three
lines inside cards.markdown, and the copy a v3 brief keeps in launch_briefs.data → first_steps).

New verdicts are checked as they are written (llm.price_free in llm.enrich). Verdicts written before that stay
as they are: the pipeline only re-judges events inside its 48h window, and on 2026-12-18 every one of the 16
leads at 50+ that showed a price like 「定价 99-199 元」 was an older verdict outside it.

An amount counts as sourced when the same sum is written in the event's own posts (title and full text of every
raw item behind it). Nothing else in a verdict is touched: score, headline, risk and the wording around the
amount stay.

    python scripts/scrub_next_steps.py DB            # report only; no model call, so --apply writes exactly this
    python scripts/scrub_next_steps.py DB --apply
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys

from firstsignal import llm

STEP = re.compile(r"^(\d)\. (.*)$")


def material(conn: sqlite3.Connection, title: str, items: list[dict]) -> str:
    """Everything the event's posts say: the stored items carry titles only, the text is in raw_items."""
    parts = [title or ""] + [str(it.get("title") or "") for it in items]
    urls = [it["url"] for it in items if it.get("url")]
    for k in range(0, len(urls), 400):
        chunk = urls[k:k + 400]
        for t, x in conn.execute(f"SELECT title, text FROM raw_items WHERE url IN ({','.join('?' * len(chunk))})", chunk):
            parts += [t or "", x or ""]
    return "\n".join(parts)


def card_steps(markdown: str) -> list[tuple[int, str]]:
    """(line number, text) of the numbered lines under 「### 下一步」 in a card."""
    lines, out, inside = markdown.split("\n"), [], False
    for n, line in enumerate(lines):
        if line.startswith("### "):
            inside = line.startswith("### 下一步")
        elif inside and (m := STEP.match(line)):
            out.append((n, m.group(2)))
    return out


def find(conn: sqlite3.Connection) -> list[dict]:
    """Every stored list of next steps with an amount its event does not contain."""
    jobs = []
    for eid, title, items_json, llm_json in conn.execute(
            "SELECT id, title, items_json, llm_json FROM events WHERE llm_json IS NOT NULL"):
        verdict = json.loads(llm_json) or {}
        ideas = verdict.get("bridge_ideas_zh")
        if not isinstance(ideas, list) or not any(isinstance(s, str) and llm._MONEY.search(s) for s in ideas):
            continue
        mat = material(conn, title, json.loads(items_json))
        if any(llm.unsourced_amounts(s, mat) for s in ideas if isinstance(s, str)):
            jobs.append({"kind": "event", "id": eid, "ideas": ideas, "material": mat})
    for eid, lens, markdown in conn.execute("SELECT event_id, lens, markdown FROM cards"):
        steps = card_steps(markdown or "")
        if not any(llm._MONEY.search(s) for _, s in steps):
            continue
        ev = conn.execute("SELECT title, items_json FROM events WHERE id=?", (eid,)).fetchone()
        mat = material(conn, ev[0], json.loads(ev[1])) if ev else ""
        if any(llm.unsourced_amounts(s, mat) for _, s in steps):
            jobs.append({"kind": "card", "id": eid, "lens": lens, "ideas": [s for _, s in steps],
                         "lines": [n for n, _ in steps], "material": mat})
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='launch_briefs'").fetchone():
        # v3 briefs keep their own word-for-word copy of 「下一步」 (the list their hours were estimated for)
        for eid, data in conn.execute("SELECT event_id, data FROM launch_briefs"):
            brief = json.loads(data) or {}
            steps = brief.get("first_steps")
            if brief.get("steps_basis") != "judgement" or not isinstance(steps, list):
                continue
            ideas = [s.get("step_zh") if isinstance(s, dict) else None for s in steps]
            if not any(isinstance(s, str) and llm._MONEY.search(s) for s in ideas):
                continue
            ev = conn.execute("SELECT title, items_json FROM events WHERE id=?", (eid,)).fetchone()
            mat = material(conn, ev[0], json.loads(ev[1])) if ev else ""
            if any(llm.unsourced_amounts(s, mat) for s in ideas if isinstance(s, str)):
                jobs.append({"kind": "brief", "id": eid, "ideas": ideas, "material": mat})
    return jobs


def main(path: str, apply: bool) -> int:
    conn = sqlite3.connect(path, timeout=60)
    jobs = find(conn)
    results = [llm.price_free(j["ideas"], j["material"]) for j in jobs]
    left = 0
    for job, (new, cut) in zip(jobs, results):
        job["new"] = new
        for old, now in zip(job["ideas"], new):
            if old != now:
                print(f"[{job['kind']} {job['id']}]\n  - {old}\n  + {now}")
        left += sum(1 for s in new if isinstance(s, str) and llm.unsourced_amounts(s, job["material"]))
    events = [j for j in jobs if j["kind"] == "event"]
    cards = [j for j in jobs if j["kind"] == "card"]
    briefs = [j for j in jobs if j["kind"] == "brief"]
    print(f"{len(events)} verdicts and {len(cards)} cards and {len(briefs)} briefs with a made-up amount; "
          f"{sum(1 for j in jobs for a, b in zip(j['ideas'], j['new']) if a != b)} lines rewritten; {left} still carry one")
    if not apply:
        print("report only — run again with --apply to write")
        return left
    with conn:
        for j in events:
            row = conn.execute("SELECT llm_json FROM events WHERE id=?", (j["id"],)).fetchone()
            verdict = json.loads(row[0]) if row and row[0] else None
            if not verdict or verdict.get("bridge_ideas_zh") != j["ideas"]:
                print(f"[event {j['id']}] changed since it was read — left alone")
                continue
            verdict["bridge_ideas_zh"] = j["new"]
            conn.execute("UPDATE events SET llm_json=? WHERE id=?", (json.dumps(verdict, ensure_ascii=False), j["id"]))
        for j in cards:
            row = conn.execute("SELECT markdown FROM cards WHERE event_id=? AND lens=?", (j["id"], j["lens"])).fetchone()
            lines = (row[0] if row else "").split("\n")
            if [s for _, s in card_steps(row[0] if row else "")] != j["ideas"]:
                print(f"[card {j['id']}] changed since it was read — left alone")
                continue
            for n, text in zip(j["lines"], j["new"]):
                lines[n] = f"{STEP.match(lines[n]).group(1)}. {text}"
            conn.execute("UPDATE cards SET markdown=? WHERE event_id=? AND lens=?", ("\n".join(lines), j["id"], j["lens"]))
        for j in briefs:
            row = conn.execute("SELECT data FROM launch_briefs WHERE event_id=?", (j["id"],)).fetchone()
            brief = json.loads(row[0]) if row else {}
            steps = brief.get("first_steps") if isinstance(brief.get("first_steps"), list) else []
            if [s.get("step_zh") if isinstance(s, dict) else None for s in steps] != j["ideas"]:
                print(f"[brief {j['id']}] changed since it was read — left alone")
                continue
            for s, text in zip(steps, j["new"]):
                if isinstance(s, dict):
                    s["step_zh"] = text
            conn.execute("UPDATE launch_briefs SET data=? WHERE event_id=?", (json.dumps(brief, ensure_ascii=False), j["id"]))
    print("written")
    return left


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(1 if main(sys.argv[1], "--apply" in sys.argv[2:]) else 0)
