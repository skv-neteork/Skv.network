"""Event to board-task links. A failure here never raises into a turn.

event_task(event_id, task_id, ts) is created on the connection that is passed in.
SKV_BOARD_TASK_DB, when set, is the sqlite file note_turn opens. Otherwise the
account board database is used. Search weighting is applied only when the caller
has SKV_CA_TASKW on.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time

_TASK = re.compile(r"\bT\d+\b")


def extract_task_ids(text):
    """Unique T-ids in first-seen order. Empty text yields []."""
    if not text:
        return []
    return list(dict.fromkeys(_TASK.findall(str(text))))


def link_event(conn, event_id, task_ids):
    """INSERT OR REPLACE one row per task id. None conn or empty ids is a no-op."""
    if not conn or not event_id or not task_ids:
        return
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS event_task("
            "event_id TEXT, task_id TEXT, ts REAL, PRIMARY KEY(event_id, task_id))"
        )
        ts = time.time()
        for tid in task_ids:
            tid = str(tid or "").strip()
            if not tid:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO event_task (event_id, task_id, ts) VALUES (?,?,?)",
                (str(event_id), tid, ts),
            )
        conn.commit()
    except Exception:
        return


def task_weight(conn, event_id):
    """1.15 if any linked task is open/doing, 0.9 if every linked task is closed/done, else 1.0."""
    if not conn or not event_id:
        return 1.0
    try:
        rows = conn.execute(
            "SELECT b.status FROM event_task et "
            "JOIN board_items b ON et.task_id = b.item_id "
            "WHERE et.event_id = ?",
            (str(event_id),),
        ).fetchall()
        statuses = [str(row[0]).lower() for row in rows if row and row[0]]
        if not statuses:
            return 1.0
        if any(s in ("open", "doing") for s in statuses):
            return 1.15
        if all(s in ("closed", "done") for s in statuses):
            return 0.9
        return 1.0
    except Exception:
        return 1.0


def active_doing(conn):
    """item_id of the active doing/open task, or ''."""
    if not conn:
        return ""
    queries = (
        "SELECT item_id FROM board_items WHERE lower(coalesce(status,'')) IN ('doing','open') "
        "AND coalesce(kind,'task')='task' AND coalesce(removed,0)=0 "
        "ORDER BY updated_at DESC LIMIT 1",
        "SELECT item_id FROM board_items WHERE lower(coalesce(status,'')) IN ('doing','open') "
        "ORDER BY rowid DESC LIMIT 1",
    )
    for sql in queries:
        try:
            row = conn.execute(sql).fetchone()
            if row and row[0]:
                return str(row[0])
        except Exception:
            continue
    return ""


def _near_open(conn, event_ids):
    ids = [e for e in (event_ids or []) if e][:40]
    if not conn or not ids:
        return False
    try:
        marks = ",".join("?" * len(ids))
        row = conn.execute(
            "SELECT 1 FROM event_task et JOIN board_items b ON et.task_id = b.item_id "
            "WHERE et.event_id IN (%s) AND lower(b.status) IN ('open','doing') LIMIT 1" % marks,
            [str(e) for e in ids],
        ).fetchone()
        return bool(row)
    except Exception:
        return False


def apply_task_weights(conn, fused, query=""):
    """Scale (event_id, score) pairs.

    Applied when the query names a T-id or a hit is linked to an open/doing task.
    Otherwise the list is returned unchanged. Never raises.
    """
    try:
        if not conn or not fused:
            return fused
        if not extract_task_ids(query or "") and not _near_open(conn, [e for e, _s in fused[:40]]):
            return list(fused)
        out = []
        for e, s in fused:
            try:
                w = task_weight(conn, e)
            except Exception:
                w = 1.0
            out.append((e, float(s) * float(w)))
        out.sort(key=lambda x: -x[1])
        return out
    except Exception:
        return fused


def _open(uid):
    path = (os.environ.get("SKV_BOARD_TASK_DB") or "").strip()
    if path:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        return sqlite3.connect(path, timeout=5)
    if not uid:
        return None
    from app import board as _b
    return _b._conn(uid)


def scale_fused(uid, query, fused):
    """Open the board db and apply task weights. Never raises."""
    try:
        if not fused:
            return fused
        conn = _open(uid)
        if conn is None:
            return fused
        try:
            return apply_task_weights(conn, fused, query)
        finally:
            conn.close()
    except Exception:
        return fused


def note_turn(uid, event_id, query="", answer="", duty="", task_done=False):
    """Link this event to explicit T-ids, and to the active doing task when the
    text names none or the turn marks the task done. Never raises.
    """
    try:
        if not event_id:
            return
        text = " ".join(str(x or "") for x in (query, answer, duty))
        ids = extract_task_ids(text)
        conn = _open(uid)
        if conn is None:
            return
        try:
            if task_done or not ids:
                active = active_doing(conn)
                if active and active not in ids:
                    ids.append(active)
            if ids:
                link_event(conn, event_id, ids)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        return
