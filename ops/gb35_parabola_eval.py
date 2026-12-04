"""GB-35 item 11 eval. Does not load the embedding model on import.

The concept layer is cancelled and is not measured here. The 2-level parabola
is not implemented. This file scores the stable-fact layer (A) and the one-step
vocab fallback (B) from an explicit --scores JSON, or prints event counts from
an explicit --db opened read-only.

No arguments: print the baskets and the fixture, then exit. Nothing is opened.

  python ops/gb35_parabola_eval.py
  python ops/gb35_parabola_eval.py --scores scores.json
  python ops/gb35_parabola_eval.py --db COPY.db

Do not point --db at a live store from the build session. The build does not run this script.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3

# Hand-picked short atomic facts for the eval fixture. Not sliced from live memory.
FIXTURE = [
    "Deniz owns the SKV memory project.",
    "Replies to Deniz are in Russian.",
    "Product UI copy stays in English.",
    "Server copy stays in English.",
    "Git push waits for an explicit OK from Deniz.",
    "Deploy waits for an explicit OK from Deniz.",
    "New search flags default off.",
    "Vector experiments run on a copy.",
    "Unit tests leave the embedding model unloaded.",
    "Grok Build implements the GB-35 branch.",
    "One task uses one clean session.",
    "Profile rows are lasting user rules.",
    "Active profile rows are the stable-fact source.",
    "Portfolio rows are included when that table exists.",
    "No separate profile_facts table is created.",
    "Stable facts use a cosine threshold near 0.66.",
    "At most two stable facts are added per turn.",
    "The seen filter does not drop a stable fact.",
    "Vocab fallback runs only when direct search is weak.",
    "Vocab fallback adds at most two events.",
    "A direct top hit stays first.",
    "Neighbour stems come from stem_ru.",
    "pymorphy is not installed in this environment.",
    "sklearn is not installed in this environment.",
    "The eval script does not load the embedding model.",
]

# Associative gaps named in the task. Surgeon event ids are the ones Deniz named.
# The other two pairs have no id in the task file; the copy run fills them.
# Three pairs are named in the task. The rest stay empty until a copy run
# fills them. No event id is invented here.
BASKET_B = [
    {
        "name": "gynecologist->surgeon",
        "queries": ["гинеколог", "врач", "терапевт"],
        "targets": ["remember_1795817013319297098", "remember_1795816854515920364"],
    },
    {
        "name": "tire-fitting->seasonal-change",
        "queries": ["шиномонтаж", "seasonal change"],
        "targets": [],
    },
    {
        "name": "limits-ran-out->grok-build",
        "queries": ["лимиты закончились", "limits ran out"],
        "targets": [],
    },
] + [
    {"name": "fill-from-copy-%02d" % i, "queries": [], "targets": [], "status": "fill-from-copy"}
    for i in range(1, 13)
]

# Direct questions. Gold ids come from --scores, not from this list.
BASKET_A = [
    "What is SKV?",
    "Who owns SKV?",
    "Which language should replies to Deniz use?",
    "Which language is the product UI?",
    "When is a git push allowed?",
    "When is a deploy allowed?",
    "What is the default for a new search flag?",
    "Where do vector experiments run?",
    "Who implements GB-35?",
    "What is a profile row?",
    "Which profile rows are scanned?",
    "Is the portfolio included?",
    "Is there a profile_facts table?",
    "What is the stable-fact cosine guess?",
    "How many stable facts per turn?",
    "Does the seen filter drop stable facts?",
    "When does vocab fallback run?",
    "How many vocab slots are allowed?",
    "Does a direct top hit move?",
    "Which stemmer is used?",
    "Is pymorphy installed?",
    "Is sklearn installed?",
    "What does the eval script refuse to load?",
    "What is the worktree branch for GB-35?",
    "What must wrap a new behaviour that can fail?",
    "Which file stores per-event vectors?",
    "What is the evec flag name?",
    "What is the signal-log flag name?",
    "What is the when-window flag name?",
    "What is the task-weight flag name?",
    "What is the breadcrumb flag name?",
    "What is the mean-vector flag name?",
]


def hit_at_k(ranked, targets, k=5):
    rel = [str(x) for x in (targets or []) if str(x)]
    if not rel:
        return None
    top = [str(x) for x in list(ranked or [])[:k]]
    return 1.0 if any(t in top for t in rel) else 0.0


def noise_at_5(ranked, ok_ids):
    top = [str(x) for x in list(ranked or [])[:5]]
    if not top:
        return 0.0
    ok = {str(x) for x in (ok_ids or [])}
    bad = sum(1 for x in top if x not in ok)
    return bad / float(len(top))


def trigger_rate(rows):
    rows = list(rows or [])
    if not rows:
        return 0.0
    fired = sum(1 for row in rows if row.get("triggered"))
    return fired / float(len(rows))


def _mean(vals):
    nums = [v for v in vals if v is not None]
    if not nums:
        return None
    return sum(nums) / float(len(nums))


def not_worse(baseline, new):
    """True when hit and mrr are present and the new numbers are not lower."""
    if not baseline or not new:
        return None
    try:
        return float(new["hit"]) + 1e-9 >= float(baseline["hit"]) and float(new["mrr"]) + 1e-9 >= float(baseline["mrr"])
    except (KeyError, TypeError, ValueError):
        return None


def query_noise(rows):
    """Per query: off-topic share in the top 5 with the descent rules and without them."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        rules = row.get("top_rules")
        raw = row.get("top_raw")
        if rules is None and raw is None:
            continue
        ok = row.get("ok_ids") or row.get("gold") or []
        out.append({
            "query": str(row.get("query") or ""),
            "noise_rules": noise_at_5(rules, ok) if rules is not None else None,
            "noise_raw": noise_at_5(raw, ok) if raw is not None else None,
        })
    return out


def mode_report(rows):
    """Hit@5 for the blend descent score and for cosine-to-query only."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if "blend_top" not in row and "q0_top" not in row:
            continue
        targets = row.get("targets") or []
        out.append({
            "query": str(row.get("query") or row.get("name") or ""),
            "hit_blend": hit_at_k(row.get("blend_top"), targets),
            "hit_q0": hit_at_k(row.get("q0_top"), targets),
        })
    return out


def summarize(payload):
    """Score a precomputed JSON. No database and no embedding model."""
    payload = payload or {}
    b_rows = list(payload.get("basket_b") or [])
    a_rows = list(payload.get("basket_a") or [])
    a_hits = []
    b_hits = []
    for row in b_rows:
        targets = row.get("targets") or []
        a_hits.append(hit_at_k(row.get("a_top"), targets))
        b_hits.append(hit_at_k(row.get("b_top"), targets))
    noises = [noise_at_5(row.get("top"), row.get("ok_ids") or row.get("gold")) for row in a_rows]
    return {
        "events": payload.get("events"),
        "dialogue": payload.get("dialogue"),
        "profile_rows": payload.get("profile_rows"),
        "basket_b_n": len(b_rows),
        "basket_a_n": len(a_rows),
        "Hit@5_Assoc_A": _mean(a_hits),
        "Hit@5_Assoc_AB": _mean(b_hits),
        "Noise@5": _mean(noises),
        "queries": query_noise(payload.get("queries")),
        "modes": mode_report(payload.get("queries")),
        "Trigger_Rate_A": trigger_rate([{"triggered": r.get("a_triggered")} for r in b_rows]),
        "Trigger_Rate_B": trigger_rate([{"triggered": r.get("b_triggered")} for r in b_rows]),
        "Trigger_Rate_direct": trigger_rate(a_rows),
        "8-gold": not_worse((payload.get("gold8") or {}).get("baseline"), (payload.get("gold8") or {}).get("new")),
        "T95": not_worse((payload.get("t95") or {}).get("baseline"), (payload.get("t95") or {}).get("new")),
    }


def event_counts(db_path):
    """Read-only counts. The caller passes the copy path."""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=5)
    try:
        events = conn.execute("SELECT count(*) FROM event_metadata").fetchone()[0]
        dialogue = conn.execute(
            "SELECT count(*) FROM event_metadata WHERE raw_dialogue IS NOT NULL AND raw_dialogue != ''"
        ).fetchone()[0]
        try:
            profile = conn.execute(
                "SELECT count(*) FROM profile_rows WHERE status='active'"
            ).fetchone()[0]
        except sqlite3.Error:
            profile = None
        return {"events": events, "dialogue": dialogue, "profile_rows": profile}
    finally:
        conn.close()


def _fmt(v):
    if v is None:
        return "n/a"
    if isinstance(v, bool):
        return "not worse" if v else "worse"
    if isinstance(v, float):
        return "%.4f" % v
    return str(v)


def print_report(report):
    print("events %s" % _fmt(report.get("events")))
    print("dialogue %s" % _fmt(report.get("dialogue")))
    print("profile_rows %s" % _fmt(report.get("profile_rows")))
    print("basket_b %s" % report.get("basket_b_n"))
    print("basket_a %s" % report.get("basket_a_n"))
    print("Hit@5_Assoc A %s" % _fmt(report.get("Hit@5_Assoc_A")))
    print("Hit@5_Assoc A+B %s" % _fmt(report.get("Hit@5_Assoc_AB")))
    print("Noise@5 %s" % _fmt(report.get("Noise@5")))
    for row in report.get("queries") or []:
        print("query %s" % (row.get("query") or ""))
        print("Noise@5 with rules %s" % _fmt(row.get("noise_rules")))
        print("Noise@5 raw %s" % _fmt(row.get("noise_raw")))
    for row in report.get("modes") or []:
        print("query %s" % (row.get("query") or ""))
        print("Hit@5 blend %s" % _fmt(row.get("hit_blend")))
        print("Hit@5 q0 %s" % _fmt(row.get("hit_q0")))
    print("Trigger_Rate A %s" % _fmt(report.get("Trigger_Rate_A")))
    print("Trigger_Rate B %s" % _fmt(report.get("Trigger_Rate_B")))
    print("Trigger_Rate direct %s" % _fmt(report.get("Trigger_Rate_direct")))
    print("8-gold %s" % _fmt(report.get("8-gold")))
    print("T95 %s" % _fmt(report.get("T95")))


def print_plan():
    print("GB-35 item 11 eval plan. No database opened.")
    print("fixture %d" % len(FIXTURE))
    print("basket_a %d" % len(BASKET_A))
    print("basket_b %d" % len(BASKET_B))
    for row in BASKET_B:
        print("pair %s queries %s targets %s" % (row["name"], ",".join(row["queries"]), ",".join(row["targets"]) or "-"))
    print("A is the stable-fact layer. B is the vocab fallback on top of A.")
    print("Pass --scores to print Hit@5_Assoc, Noise@5, Trigger_Rate, 8-gold, T95.")
    print("Pass --db COPY.db to print read-only event counts.")


def main(argv=None):
    p = argparse.ArgumentParser(description="GB-35 item 11 eval (does not load an embedding model)")
    p.add_argument("--scores", default="", help="Precomputed JSON. No model, no scan of live memory.")
    p.add_argument("--db", default="", help="Copy sqlite, opened read-only, counts only.")
    args = p.parse_args(argv)
    if not args.scores and not args.db:
        print_plan()
        return 0
    payload = {}
    if args.scores:
        with open(args.scores, encoding="utf-8") as fh:
            payload = json.load(fh)
    if args.db:
        if not os.path.isfile(args.db):
            print("db missing")
            return 2
        payload.update(event_counts(args.db))
    print_report(summarize(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
