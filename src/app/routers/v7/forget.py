# Forget, purge, and deep-recall scan moved unchanged from v7_core.
import logging
import os
import re
import threading
import time as _time
from datetime import datetime, timezone
from typing import Dict
from fastapi import HTTPException

logger = logging.getLogger("app.routers.v7_core")

FORGET_TTL_S = 300
FORGET_RETENTION_S = int(os.environ.get("SKV_FORGET_RETENTION_S", str(30 * 86400)))   # archive kept 30 days
FORGET_PURGE_INTERVAL_S = int(os.environ.get("SKV_FORGET_PURGE_INTERVAL_S", "86400"))
FORGET_WARNING = "These records will be removed from memory now. You can restore them within 30 days; after that they are deleted permanently."

def _forget_db(user_id):
    from app import shelves as _sh
    conn = _sh.connect(user_id)  # ensures shelf columns exist
    conn.execute("CREATE TABLE IF NOT EXISTS forget_requests (token TEXT PRIMARY KEY, ids_json TEXT, created REAL, used INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE IF NOT EXISTS event_forgotten AS SELECT * FROM event_metadata WHERE 0")
    have = {r[1] for r in conn.execute("PRAGMA table_info(event_forgotten)")}
    for col in [r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")] + ["forgotten_at", "archived_at"]:
        if col not in have:
            conn.execute(f"ALTER TABLE event_forgotten ADD COLUMN {col} TEXT")
    if "archived_at" not in have:   # older archive rows: archived when they were forgotten
        conn.execute("UPDATE event_forgotten SET archived_at = COALESCE(forgotten_at, datetime('now')) WHERE archived_at IS NULL")
    return conn


def _l1_archive_table(conn):
    have = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_l1'").fetchone()
    if not have:
        return False
    conn.execute("CREATE TABLE IF NOT EXISTS summary_l1_forgotten AS SELECT * FROM summary_l1 WHERE 0")
    hv = {r[1] for r in conn.execute("PRAGMA table_info(summary_l1_forgotten)")}
    for col in [r[1] for r in conn.execute("PRAGMA table_info(summary_l1)")] + ["forget_token", "archived_at"]:
        if col not in hv:
            conn.execute(f"ALTER TABLE summary_l1_forgotten ADD COLUMN {col} TEXT")
    return True


def _forget_l1(conn, token, gone_rowids, gone_ids=()):
    """Archive L1 summaries whose whole range was forgotten, or that were written by a forgotten remember call
    (session_id == event id suffix). Same 30-day window as the turns."""
    if not gone_rowids or not _l1_archive_table(conn):
        return 0
    cols = [r[1] for r in conn.execute("PRAGMA table_info(summary_l1)")]
    if "to_rowid" not in cols:
        return 0
    colstr = ",".join(cols)
    alive = lambda a, b: conn.execute("SELECT 1 FROM event_metadata WHERE rowid BETWEEN ? AND ? LIMIT 1", (a, b)).fetchone()
    n = 0
    sids = {i.split("::", 1)[-1] for i in gone_ids}
    for rid, fr, to, sid in conn.execute("SELECT rowid, from_rowid, to_rowid, session_id FROM summary_l1 WHERE to_rowid BETWEEN ? AND ? OR to_rowid IS NULL", (min(gone_rowids), max(gone_rowids))).fetchall():
        if sid not in sids:
            if to is None:
                continue
            fr = fr or to
            if not any(r in gone_rowids for r in range(fr, to + 1)) or alive(fr, to):
                continue
        conn.execute(f"INSERT INTO summary_l1_forgotten ({colstr}, forget_token, archived_at) SELECT {colstr}, ?, datetime('now') FROM summary_l1 WHERE rowid=?", (token, rid))
        conn.execute("DELETE FROM summary_l1 WHERE rowid=?", (rid,))
        n += 1
    return n


def _restore_l1(conn, token):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_l1_forgotten'").fetchone():
        return 0
    cols = ",".join(r[1] for r in conn.execute("PRAGMA table_info(summary_l1)"))
    cur = conn.execute(f"INSERT OR IGNORE INTO summary_l1 ({cols}) SELECT {cols} FROM summary_l1_forgotten WHERE forget_token=? AND archived_at > datetime('now', ?)",
                       (token, f"-{FORGET_RETENTION_S} seconds"))
    conn.execute("DELETE FROM summary_l1_forgotten WHERE forget_token=? AND archived_at > datetime('now', ?)", (token, f"-{FORGET_RETENTION_S} seconds"))
    return cur.rowcount


def _purge_at(archived_at_epoch):
    return datetime.fromtimestamp(archived_at_epoch + FORGET_RETENTION_S, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def purge_forgotten(user_id, retention_s=None):
    """Permanently delete archive rows older than the retention window, plus their vectors, FTS rows and tokens."""
    import time as _t
    retention_s = FORGET_RETENTION_S if retention_s is None else retention_s
    conn = _forget_db(user_id)
    try:
        own = user_id + "::%"
        ids = [r[0] for r in conn.execute(
            "SELECT event_id FROM event_forgotten WHERE event_id LIKE ? AND archived_at <= datetime('now', ?)",
            (own, f"-{int(retention_s)} seconds"))]
        if ids:
            qs = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM event_forgotten WHERE event_id IN ({qs})", ids)
            for tbl in ("events_fts", "personal_vectors", "pvec_mml12"):
                try:
                    conn.execute(f"DELETE FROM {tbl} WHERE event_id IN ({qs})", ids)
                except Exception:
                    pass
        try:
            conn.execute("DELETE FROM summary_l1_forgotten WHERE archived_at <= datetime('now', ?)", (f"-{int(retention_s)} seconds",))
        except Exception:
            pass
        conn.execute("DELETE FROM forget_requests WHERE created < ?", (_t.time() - retention_s - FORGET_TTL_S,))
        conn.commit()
    finally:
        conn.close()
    if ids:
        try:
            from app import semantic as _sem
            _sem.purge_vectors(user_id, ids)
        except Exception as exc:
            print(f"[purge] vectors skipped: {exc}", flush=True)
    return ids


def purge_forgotten_all(retention_s=None):
    """Run the purge for every account that has an archive table."""
    import sqlite3 as _sq, glob as _glob, json as _json, time as _t
    total = {}
    for path in sorted(_glob.glob("/data/skv/metadata_store/*.db")):
        try:
            c = _sq.connect(path, timeout=10)
            try:
                if not c.execute("SELECT 1 FROM sqlite_master WHERE name='event_forgotten'").fetchone():
                    continue
                users = {r[0].split("::", 1)[0] for r in c.execute("SELECT event_id FROM event_forgotten") if "::" in (r[0] or "")}
            finally:
                c.close()
            for u in users:
                n = purge_forgotten(u, retention_s)
                if n:
                    total[u] = len(n)
        except Exception as exc:
            print(f"[purge] {path}: {exc}", flush=True)
    try:
        with open("/data/skv/forget_purge_state.json", "w") as f:
            _json.dump({"last_run": datetime.now(timezone.utc).isoformat(), "purged": total, "retention_s": retention_s or FORGET_RETENTION_S}, f)
    except Exception:
        pass
    if total:
        print(f"[purge] permanently deleted: {total}", flush=True)
    return total

def _purge_loop():
    import time as _t
    _t.sleep(120)   # let the API warm up after a restart; the job is idempotent, so restarts lose nothing
    while True:
        try:
            purge_forgotten_all()
        except Exception as exc:
            print(f"[purge] loop error: {exc}", flush=True)
        _t.sleep(FORGET_PURGE_INTERVAL_S)

def _forget_apply(req, restore=False):
    import json as _json, time as _t
    if not req.user_id:
        raise HTTPException(401, "API key required")
    conn = _forget_db(req.user_id)
    try:
        row = conn.execute("SELECT ids_json, created, used FROM forget_requests WHERE token=?", (req.token,)).fetchone()
        if not row:
            raise HTTPException(404, "Unknown token")
        ids = [i for i in _json.loads(row[0]) if i.startswith(req.user_id + "::")]
        if not restore:
            if not getattr(req, "user_confirmed", False):
                raise HTTPException(428, "Explicit user confirmation required: show the preview, tell the user '" + FORGET_WARNING + "', get an explicit yes, then send user_confirmed=true")
            if row[2]:
                raise HTTPException(409, "Token already used")
            if _t.time() - row[1] > FORGET_TTL_S:
                raise HTTPException(410, "Token expired, run preview again")
        cols = [c[1] for c in conn.execute("PRAGMA table_info(event_metadata)")]
        colstr = ",".join(cols)
        moved = 0
        gone_rowids = set()
        for eid in ids:
            if not restore:
                _r = conn.execute("SELECT rowid FROM event_metadata WHERE event_id=?", (eid,)).fetchone()
                if _r:
                    gone_rowids.add(_r[0])
                cur = conn.execute(f"INSERT INTO event_forgotten ({colstr}, forgotten_at, archived_at) SELECT {colstr}, datetime('now'), datetime('now') FROM event_metadata WHERE event_id=?", (eid,))
                if cur.rowcount:
                    conn.execute("DELETE FROM event_metadata WHERE event_id=?", (eid,))
                    try:
                        conn.execute("DELETE FROM events_fts WHERE event_id=?", (eid,))
                    except Exception:
                        pass
                    moved += 1
            else:
                cur = conn.execute(f"INSERT OR IGNORE INTO event_metadata ({colstr}) SELECT {colstr} FROM event_forgotten WHERE event_id=? AND archived_at > datetime('now', ?)",
                                   (eid, f"-{FORGET_RETENTION_S} seconds"))
                if cur.rowcount:
                    raw = conn.execute("SELECT raw_dialogue FROM event_metadata WHERE event_id=?", (eid,)).fetchone()
                    try:
                        conn.execute("INSERT INTO events_fts(event_id, raw_dialogue) VALUES (?,?)", (eid, raw[0] if raw else ""))
                    except Exception:
                        pass
                    conn.execute("DELETE FROM event_forgotten WHERE event_id=?", (eid,))
                    moved += 1
        try:
            l1_moved = _restore_l1(conn, req.token) if restore else _forget_l1(conn, req.token, gone_rowids, [i for i in ids])
        except Exception as exc:
            l1_moved = 0
            print(f"[forget] L1 archive skipped: {exc}", flush=True)
        conn.execute("UPDATE forget_requests SET used=? WHERE token=?", (0 if restore else 1, req.token))
        conn.commit()
    finally:
        conn.close()
    try:
        from app import semantic as _sem
        _sem.mark_forgotten(req.user_id, ids, restore=restore)
    except Exception as exc:
        print(f"[forget] vector mark skipped: {exc}", flush=True)
    now = _t.time()
    if restore:
        return {"status": "restored", "count": moved, "l1_restored": l1_moved, "event_ids": ids,
                "note": "Back in memory." if moved else "Nothing to restore: the 30-day window passed or the items were already restored."}
    return {"status": "forgotten", "count": moved, "l1_archived": l1_moved, "event_ids": ids,
            "archived_at": datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "purge_at": _purge_at(now), "retention_days": FORGET_RETENTION_S // 86400,
            "note": "Removed from memory. Restorable with POST /api/v7/memory/forget/restore and the same token until purge_at; then deleted permanently."}

# ---------------- Deep recall (background job) ----------------
# POST /recall/deep {topic} -> job_id at once; GET /recall/deep/{job_id} -> status/partial/final.
# Owner-scoped: a job is visible only to the key that started it.
_DEEP_JOBS: Dict[str, dict] = {}
_DEEP_LOCK = threading.Lock()
_DEEP_TTL_S = 3600

def _ts_key(ts):
    """Sortable 'YYYY-MM-DD HH:MM' from either '2026-10-18 11:14' or '00:07, 10.10.2026'."""
    ts = (ts or "").strip()
    m = re.match(r"(\d{1,2}):(\d{2}),\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", ts)
    if m:
        h, mi, d, mo, y = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d} {int(h):02d}:{mi}"
    return ts


def _deep_scan(job_id, user_id, topic, limit):
    import sqlite3 as _sq
    from app import semantic as _se, shelves as _sh
    job = _DEEP_JOBS[job_id]
    try:
        job["status"] = "running"
        sem, vec = _se.semantic_events(user_id, topic, k=limit)
        fts = _se.fts_ranked(user_id, topic, limit=limit)
        fused = _se.rrf(sem, fts)[:limit]
        job["partial"] = {"stage": "ranked", "candidates": len(fused)}
        ids = [e for e, _ in fused if e.startswith(user_id + "::")]
        score = dict(fused)
        conn = _sh.connect(user_id)
        try:
            rows = conn.execute(
                "SELECT event_id, time_str, kind, source, project, substr(raw_dialogue,1,400) FROM event_metadata WHERE event_id IN (%s)"
                % ",".join("?" * len(ids)), ids).fetchall() if ids else []
        finally:
            conn.close()
        items = []
        for eid, ts, kind, source, project, raw in rows:
            crit = ">>>" in (raw or "")
            imp = round(score.get(eid, 0) * 1000 + (5 if crit else 0), 3)
            items.append({"event_id": eid, "time": ts, "shelf": kind or "dialogue", "source": source or "",
                          "project": project or "", "critical": crit, "importance": imp, "text": raw or ""})
        groups = {}
        for it in items:
            groups.setdefault(it["shelf"], []).append(it)
        for g in groups.values():
            g.sort(key=lambda x: _ts_key(x["time"]), reverse=True)
        summaries = []
        try:
            for sid, sc in _se.search_l1(user_id, vec, k=5):
                summaries.append({"id": sid, "score": round(float(sc), 3)})
        except Exception:
            pass
        times = sorted(_ts_key(t["time"]) for t in items if t["time"])
        top = sorted(items, key=lambda x: -x["importance"])[:5]
        job["final"] = {
            "summary": {
                "topic": topic, "total": len(items),
                "by_shelf": {k: len(v) for k, v in groups.items()},
                "time_range": [times[0], times[-1]] if times else [],
                "critical": sum(1 for t in items if t["critical"]),
                "top": [{"event_id": t["event_id"], "time": t["time"], "shelf": t["shelf"], "text": t["text"][:200]} for t in top],
            },
            "groups": groups,
            "related_l1": summaries,
        }
        job["partial"] = None
        job["status"] = "done"
    except Exception as e:
        logger.exception("deep recall failed")
        job["status"] = "error"
        job["error"] = str(e)[:200]
    job["finished"] = _time.time()
