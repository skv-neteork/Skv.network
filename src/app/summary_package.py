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


def l1_instruction(count: int, source_ids_csv: str, backlog_remaining: int = 0) -> str:
    prefix = (
        "MANDATORY L1 SUMMARY (%d oldest uncovered turns; FIFO backlog, %d more remaining after this batch): "
        % (int(count), int(backlog_remaining))
        if int(backlog_remaining or 0) > 0
        else "MANDATORY L1 SUMMARY (%d turns): " % int(count)
    )
    return (
        prefix
        + "Read the raw turns below and prev_l1 (for continuity). "
        "Write a concise, factual L1 summary covering decisions, outcomes, topics, and key facts. "
        "If any lasting critical facts, constraints, or decisions appeared, also include them in "
        'critical="<fact 1> | <fact 2>". '
        "Save on your next turn call: "
        'turn(..., l1_summary="<your L1 summary>", source_event_ids="%s", critical="<optional critical lines>"). '
        "Do NOT skip this mandatory duty."
    ) % (source_ids_csv,)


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


def _table_cols(conn, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def _merge_intervals(intervals):
    clean = []
    for lo, hi in intervals or []:
        try:
            a, b = int(lo or 0), int(hi or 0)
        except (TypeError, ValueError):
            continue
        if b <= 0:
            continue
        if a <= 0 or a > b:
            a = 1
        clean.append((a, b))
    if not clean:
        return []
    clean.sort()
    merged = [clean[0]]
    for a, b in clean[1:]:
        pa, pb = merged[-1]
        if a <= pb + 1:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def _is_covered(rowid: int, merged_intervals) -> bool:
    for lo, hi in merged_intervals:
        if rowid < lo:
            return False
        if lo <= rowid <= hi:
            return True
    return False


def _scope_for(conn, user_id="", chain_id=None, shared_conn=None):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return None
    try:
        from app import memory_lines as _ml
        uid = str(user_id or "").strip()
        if not uid:
            uid = _ml.resolve_uid(conn) or ""
        return _ml.chain_scope(conn, shared_conn, uid, ch)
    except Exception:
        return None


def find_uncovered_l1_rows(conn, chain_id=None, user_id="", shared_conn=None):
    """Return all uncovered event_metadata rows in chronological ascending order (FIFO oldest first).

    Respects chain_id strictly via memory_lines.chain_scope when provided.
    Detects both internal uncovered gaps (older than MAX(to_rowid)) and tail turns after MAX(to_rowid).
    Each element is (rowid, event_id, time_str, raw_dialogue, essence).
    """
    if conn is None:
        return []
    ch = str(chain_id or "").strip()
    if ch == "session":
        ch = ""
    ev_cols = _table_cols(conn, "event_metadata")
    l1_cols = _table_cols(conn, "summary_l1")
    if not ev_cols:
        return []

    scope = _scope_for(conn, user_id=user_id, chain_id=ch, shared_conn=shared_conn) if ch else None

    intervals = []
    if l1_cols and "to_rowid" in l1_cols:
        from_expr = "COALESCE(from_rowid, 0)" if "from_rowid" in l1_cols else "0"
        l1_ch_expr = "chain_id" if "chain_id" in l1_cols else "''"
        l1_sid_expr = "session_id" if "session_id" in l1_cols else "''"
        raw_l1 = conn.execute(
            f"SELECT {from_expr}, COALESCE(to_rowid, 0), {l1_sid_expr}, {l1_ch_expr} FROM summary_l1 WHERE COALESCE(to_rowid, 0) > 0"
        ).fetchall()
        l1_rows = []
        for fr, to, sid, rch in raw_l1:
            if scope is not None and not scope["summary_visible"]("l1", sid, fr, to, rch):
                continue
            l1_rows.append((fr, to))
        intervals = _merge_intervals(l1_rows)

    sel_time = "time_str" if "time_str" in ev_cols else "''"
    sel_raw = "raw_dialogue" if "raw_dialogue" in ev_cols else "''"
    sel_ess = "essence" if "essence" in ev_cols else "''"
    if scope is not None:
        allowed_rids = scope["allowed_rowids"]
        all_rows = [
            r for r in conn.execute(
                f"SELECT rowid, event_id, {sel_time}, {sel_raw}, {sel_ess} FROM event_metadata ORDER BY rowid ASC"
            ).fetchall()
            if int(r[0]) in allowed_rids
        ]
    elif ch and "chain_id" in ev_cols:
        all_rows = conn.execute(
            f"SELECT rowid, event_id, {sel_time}, {sel_raw}, {sel_ess} "
            "FROM event_metadata WHERE COALESCE(chain_id, '') = ? ORDER BY rowid ASC",
            (ch,),
        ).fetchall()
    else:
        all_rows = conn.execute(
            f"SELECT rowid, event_id, {sel_time}, {sel_raw}, {sel_ess} "
            "FROM event_metadata ORDER BY rowid ASC"
        ).fetchall()
    if not intervals:
        return list(all_rows)
    return [r for r in all_rows if not _is_covered(int(r[0]), intervals)]


def build_l1_package(conn, min_turns: int = L1_MIN_TURNS, max_turns: int = L1_MAX_TURNS, chain_id=None, user_id="", shared_conn=None):
    """Build a chronological FIFO L1 package (oldest uncovered 10-15 turns first), or None if < min_turns uncovered."""
    if conn is None:
        return None
    try:
        uncovered = find_uncovered_l1_rows(conn, chain_id=chain_id, user_id=user_id, shared_conn=shared_conn)
    except Exception:
        return None
    pending_total = len(uncovered)
    if pending_total < int(min_turns):
        return None
    batch = uncovered[: int(max_turns)]
    if len(batch) < int(min_turns):
        return None
    first_rowid = int(batch[0][0])
    last_rowid = int(batch[-1][0])
    backlog_remaining = max(0, pending_total - len(batch))
    is_backlog = backlog_remaining > 0

    turns = []
    source_ids = []
    for _rowid, eid, tstr, raw, ess in batch:
        sid = _short_eid(eid)
        text = _trim(raw or ess or "", L1_TURN_TEXT_CLIP)
        turns.append({
            "event_id": sid,
            "time": str(tstr or ""),
            "text": text,
        })
        if sid:
            source_ids.append(sid)

    if not source_ids:
        return None

    prev_l1 = None
    try:
        scope = _scope_for(conn, user_id=user_id, chain_id=chain_id, shared_conn=shared_conn)
        l1_cols = _table_cols(conn, "summary_l1")
        l1_ch = "chain_id" if "chain_id" in l1_cols else "''"
        cands = conn.execute(
            f"SELECT rowid, session_id, topic, summary_text, created_at, from_rowid, to_rowid, {l1_ch} "
            "FROM summary_l1 WHERE summary_text IS NOT NULL AND TRIM(summary_text) != '' "
            "ORDER BY COALESCE(to_rowid, 0) DESC, rowid DESC LIMIT 60"
        ).fetchall()
        if scope is not None:
            cands = [r for r in cands if scope["summary_visible"]("l1", r[1], r[5], r[6], r[7])]
        pr = next((r for r in cands if int(r[6] or 0) < first_rowid), None) or (cands[0] if cands else None)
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
        "backlog": is_backlog,
        "backlog_remaining": backlog_remaining,
        "from_rowid": first_rowid,
        "to_rowid": last_rowid,
        "turns": turns,
        "source_event_ids": source_ids,
        "prev_l1": prev_l1,
        "instruction": l1_instruction(len(turns), ids_csv, backlog_remaining=backlog_remaining),
    }


def build_l2_package(conn, min_l1: int = L2_MIN_L1, max_l1: int = L2_MAX_L1, chain_id=None, user_id="", shared_conn=None):
    """Build a complete L2 package from a user SQLite connection, or None if < min_l1 uncovered L1s."""
    if conn is None:
        return None
    try:
        scope = _scope_for(conn, user_id=user_id, chain_id=chain_id, shared_conn=shared_conn)
        l2_cols = _table_cols(conn, "summary_l2_blocks")
        l2_pk = "period_key" if "period_key" in l2_cols else "''"
        l2_ch = "chain_id" if "chain_id" in l2_cols else "''"
        l2_fr = "from_rowid" if "from_rowid" in l2_cols else "NULL"
        l2_to = 0
        for fr, to, src, pkey, rch in conn.execute(
            f"SELECT {l2_fr}, to_rowid, source, {l2_pk}, {l2_ch} FROM summary_l2_blocks WHERE source IN ('agent')"
        ).fetchall():
            if scope is not None and not scope["summary_visible"]("l2", f"{src or ''}:{pkey or ''}", fr, to, rch):
                continue
            if to and int(to) > l2_to:
                l2_to = int(to)
        l1_cols = _table_cols(conn, "summary_l1")
        l1_ch = "chain_id" if "chain_id" in l1_cols else "''"
        all_l1 = conn.execute(
            f"SELECT rowid, session_id, topic, summary_text, created_at, from_rowid, to_rowid, {l1_ch} "
            "FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ? ORDER BY rowid ASC",
            (int(l2_to),),
        ).fetchall()
        if scope is not None:
            all_l1 = [r for r in all_l1 if scope["summary_visible"]("l1", r[1], r[5], r[6], r[7])]
        pending_total = len(all_l1)
    except Exception:
        return None
    if int(pending_total) < int(min_l1):
        return None
    rows = all_l1[: int(max_l1)]
    if len(rows) < int(min_l1):
        return None
    l1_list = []
    l1_ids = []
    for rid, sid, topic, text, ts, fr, tr, _rch in rows:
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
