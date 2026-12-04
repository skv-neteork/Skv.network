"""Undirected links between a turn and the events it used.

event_links is created on the connection that is passed in.
A failure never raises into the turn.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time

_EV = re.compile(r"\[ev:([^\]\s]+)\]")


def explicit_ids(text):
    try:
        out, seen = [], set()
        for raw in _EV.findall(text or ""):
            ev = str(raw).split("::")[-1].strip()
            if ev and ev not in seen:
                seen.add(ev)
                out.append(ev)
        return out
    except Exception:
        return []


def _ensure(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS event_links ("
        "src TEXT, dst TEXT, ts REAL, kind TEXT, n INTEGER, PRIMARY KEY(src, dst))"
    )


def _degree(conn, node):
    row = conn.execute(
        "SELECT COUNT(*) FROM event_links WHERE src=? OR dst=?", (node, node)
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _touch(conn, a, b, kind, ts):
    pair = sorted((str(a), str(b)))
    src, dst = pair[0], pair[1]
    if not src or not dst or src == dst:
        return
    row = conn.execute("SELECT n FROM event_links WHERE src=? AND dst=?", (src, dst)).fetchone()
    if row:
        n = int(row[0] or 0) + 1
        if n <= 200:
            conn.execute(
                "UPDATE event_links SET n=?, ts=? WHERE src=? AND dst=?",
                (n, ts, src, dst),
            )
        return
    if _degree(conn, src) >= 200 or _degree(conn, dst) >= 200:
        return
    conn.execute(
        "INSERT OR IGNORE INTO event_links(src, dst, ts, kind, n) VALUES(?, ?, ?, ?, 1)",
        (src, dst, ts, kind or "usage"),
    )


def link(conn, used_ids, cur_id, kind="usage"):
    """Link each used id to cur_id. Self-links and a null conn are ignored."""
    try:
        if conn is None or not cur_id or not used_ids:
            return
        cur = str(cur_id).split("::")[-1].strip()
        if not cur:
            return
        _ensure(conn)
        ts = time.time()
        seen = set()
        for raw in used_ids:
            uid = str(raw or "").split("::")[-1].strip()
            if not uid or uid == cur or uid in seen:
                # a repeated id still bumps n; a self-link does not
                if uid and uid == cur:
                    continue
                if not uid:
                    continue
            if uid in seen and uid != cur:
                _touch(conn, uid, cur, kind, ts)
                continue
            seen.add(uid)
            _touch(conn, uid, cur, kind, ts)
        conn.commit()
    except Exception:
        return


def neighbours(conn, seed_ids, limit=10):
    """Neighbours of the seeds, then one hop further, heaviest first.

    The second hop is what makes two events that were used in the same turn
    show up for each other. Seeds themselves are left out. Never raises.
    """
    try:
        if conn is None or not seed_ids:
            return []
        seeds = {str(s).split("::")[-1] for s in seed_ids if str(s or "").strip()}
        if not seeds:
            return []
        now = time.time()

        def _rows(node):
            try:
                return conn.execute(
                    "SELECT src, dst, ts, n FROM event_links WHERE src=? OR dst=?",
                    (node, node),
                ).fetchall()
            except Exception:
                return []

        def _w(ts, n):
            age = max(0.0, now - float(ts or now))
            return float(n or 0) * (1.0 / (1.0 + 0.0001 * age))

        direct = {}
        mids = []
        for sid in seeds:
            for src, dst, ts, n in _rows(sid):
                other = dst if src == sid else src
                if not other or other in seeds:
                    continue
                direct[other] = max(direct.get(other, 0.0), _w(ts, n))
                mids.append(other)
        extra = {}
        for mid in mids:
            for src, dst, ts, n in _rows(mid):
                other = dst if src == mid else src
                if not other or other in seeds or other in direct:
                    continue
                extra[other] = max(extra.get(other, 0.0), _w(ts, n))
        merged = dict(extra)
        merged.update(direct)
        ranked = sorted(merged.items(), key=lambda x: -x[1])
        return ranked[: int(limit or 10)]
    except Exception:
        return []


def _db_path():
    try:
        from app.used_ev import _db_path as _p
        return _p()
    except Exception:
        return (os.environ.get("SKV_USED_EV_DB") or "").strip()


def open_ro():
    try:
        path = _db_path()
        if not path or not os.path.isfile(path):
            return None
        return sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    except Exception:
        return None


def note_links(used_ids, cur_id, kind="usage"):
    """Write links on the used-ev database. No-ops when it is unset. Never raises."""
    try:
        path = _db_path()
        if not path or not cur_id or not used_ids:
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5)
        try:
            link(conn, used_ids, cur_id, kind=kind)
        finally:
            conn.close()
    except Exception:
        return
