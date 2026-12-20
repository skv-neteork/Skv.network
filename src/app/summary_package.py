"""T139: Complete mandatory L1 and L2 summary packages delivered via turn.

- Every 10-15 turns: L1 package with raw text + event IDs of those 10-15 turns,
  the previous L1 summary (for continuity), and a clear mandatory instruction
  for writing and saving the L1 summary (and critical lines if any).
- Every 10-15 L1 summaries: L2 package with those 10-15 L1 summaries + their IDs,
  and a clear mandatory instruction for writing and saving the L2 summary.
"""
from __future__ import annotations

L1_MIN_TURNS = 10
L1_MAX_TURNS = 15
L1_TURN_TEXT_CLIP = 600
L1_PREV_TEXT_CLIP = 1000

L2_MIN_L1 = 10
L2_MAX_L1 = 15
L2_L1_TEXT_CLIP = 600


def _short_eid(eid: str) -> str:
    s = str(eid or "").strip()
    return s.split("::")[-1] if "::" in s else s


def _trim(text: str, cap: int) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= cap:
        return s
    return s[: max(1, cap - 1)].rstrip() + "…"


def l1_instruction(count: int, source_ids_csv: str) -> str:
    return (
        "MANDATORY L1 SUMMARY (%d turns): Read the raw turns below and prev_l1 (for continuity). "
        "Write a concise, factual L1 summary covering decisions, outcomes, topics, and key facts. "
        "If any lasting critical facts, constraints, or decisions appeared, also include them in "
        'critical="<fact 1> | <fact 2>". '
        "Save on your next turn call: "
        'turn(..., l1_summary="<your L1 summary>", source_event_ids="%s", critical="<optional critical lines>"). '
        "Do NOT skip this mandatory duty."
    ) % (int(count), source_ids_csv)


def l2_instruction(count: int, source_l1_csv: str) -> str:
    return (
        "MANDATORY L2 SUMMARY (%d L1 summaries): Synthesize the L1 summaries below into a higher-level "
        "L2 period summary covering major milestones, architectural/business decisions, open threads, "
        "and lasting user context. "
        "Save on your next turn call: "
        'turn(..., l2_summary="<your L2 summary>", source_event_ids="%s", '
        'profile_review={"no_changes":true,"reason":"<why >=20 chars>"} or profile_review={"ops":[...]}). '
        "Do NOT skip this mandatory duty."
    ) % (int(count), source_l1_csv)


def build_l1_package(conn, min_turns: int = L1_MIN_TURNS, max_turns: int = L1_MAX_TURNS):
    """Build a complete L1 package from a user SQLite connection, or None if < min_turns uncovered."""
    if conn is None:
        return None
    try:
        mx = conn.execute("SELECT MAX(rowid) FROM event_metadata").fetchone()[0] or 0
        l1to = conn.execute("SELECT MAX(to_rowid) FROM summary_l1").fetchone()[0] or 0
    except Exception:
        return None
    pending_total = int(mx) - int(l1to)
    if pending_total < int(min_turns):
        return None
    rows = conn.execute(
        "SELECT rowid, event_id, time_str, raw_dialogue, essence "
        "FROM event_metadata WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
        (int(l1to), int(max_turns)),
    ).fetchall()
    if len(rows) < int(min_turns):
        return None
    turns = []
    source_ids = []
    for _rowid, eid, tstr, raw, ess in rows:
        sid = _short_eid(eid)
        text = _trim(raw or ess or "", L1_TURN_TEXT_CLIP)
        turns.append({
            "event_id": sid,
            "time": str(tstr or ""),
            "text": text,
        })
        if sid:
            source_ids.append(sid)

    prev_l1 = None
    try:
        pr = conn.execute(
            "SELECT rowid, session_id, topic, summary_text, created_at, from_rowid, to_rowid "
            "FROM summary_l1 WHERE summary_text IS NOT NULL AND TRIM(summary_text) != '' "
            "ORDER BY COALESCE(to_rowid, 0) DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if pr:
            prev_l1 = {
                "id": "l1:%d" % int(pr[0]),
                "session_id": str(pr[1] or ""),
                "topic": str(pr[2] or ""),
                "text": _trim(pr[3] or "", L1_PREV_TEXT_CLIP),
                "created_at": str(pr[4] or ""),
                "from_rowid": pr[5],
                "to_rowid": pr[6],
            }
    except Exception:
        prev_l1 = None

    ids_csv = ",".join(source_ids)
    return {
        "mandatory": True,
        "count": len(turns),
        "pending_total": pending_total,
        "turns": turns,
        "source_event_ids": source_ids,
        "prev_l1": prev_l1,
        "instruction": l1_instruction(len(turns), ids_csv),
    }


def build_l2_package(conn, min_l1: int = L2_MIN_L1, max_l1: int = L2_MAX_L1):
    """Build a complete L2 package from a user SQLite connection, or None if < min_l1 uncovered L1s."""
    if conn is None:
        return None
    try:
        l2to = conn.execute(
            "SELECT MAX(to_rowid) FROM summary_l2_blocks WHERE source IN ('agent')"
        ).fetchone()[0] or 0
        pending_total = conn.execute(
            "SELECT COUNT(*) FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ?",
            (int(l2to),),
        ).fetchone()[0] or 0
    except Exception:
        return None
    if int(pending_total) < int(min_l1):
        return None
    rows = conn.execute(
        "SELECT rowid, session_id, topic, summary_text, created_at, from_rowid, to_rowid "
        "FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ? ORDER BY rowid ASC LIMIT ?",
        (int(l2to), int(max_l1)),
    ).fetchall()
    if len(rows) < int(min_l1):
        return None
    l1_list = []
    l1_ids = []
    for rid, sid, topic, text, ts, fr, tr in rows:
        lid = "l1:%d" % int(rid)
        l1_ids.append(lid)
        l1_list.append({
            "id": lid,
            "session_id": str(sid or ""),
            "topic": str(topic or ""),
            "created_at": str(ts or ""),
            "from_rowid": fr,
            "to_rowid": tr,
            "text": _trim(text or "", L2_L1_TEXT_CLIP),
        })
    ids_csv = ",".join(l1_ids)
    return {
        "mandatory": True,
        "count": len(l1_list),
        "pending_total": int(pending_total),
        "l1_summaries": l1_list,
        "source_l1_ids": l1_ids,
        "instruction": l2_instruction(len(l1_list), ids_csv),
    }
