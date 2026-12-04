"""Append-only capture pointers. Structured data the caller already has. No model call and no summary.

GB-35 item 9 also keeps a per-turn search signal line. SKV_SIGNAL_LOG defaults
off. While it is off, the turn-signal functions return before they touch a file.
While it is on, flush() appends one JSON line to SKV_SIGNAL_LOG_PATH, or to
/data/skv/turn_signals.jsonl when that path is unset. A missing directory is
not created. At 5 MB the current file is renamed to the same path plus ".1",
and the previous ".1" is replaced.
"""
import contextvars
import json
import os
import sqlite3
import time

DEFAULT_PATH = "/data/skv/metadata_store/signal_log.db"
_TURN = contextvars.ContextVar("skv_signal_turn", default=None)
_ON = ("1", "on", "true", "yes")
_JSONL_PATH = "/data/skv/turn_signals.jsonl"
_DEFAULT_MAX = 5 * 1024 * 1024


def ensure(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS signal_log (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            ref TEXT,
            cube_id TEXT,
            extra_json TEXT,
            ts REAL NOT NULL)"""
    )


def append_pointer(conn, kind, ref="", cube_id="", extra=None, ts=None):
    """Write one capture pointer. extra is stored as given. This function does not call a model."""
    ensure(conn)
    ts = time.time() if ts is None else float(ts)
    extra_json = json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else ""
    cur = conn.execute(
        "INSERT INTO signal_log (kind, ref, cube_id, extra_json, ts) VALUES (?,?,?,?,?)",
        (str(kind)[:80], str(ref)[:300], str(cube_id)[:200], extra_json[:1000], ts),
    )
    return {"ok": True, "id": cur.lastrowid, "model_called": False}


def append_pointer_file(kind, ref="", cube_id="", extra=None, path=None):
    path = path or DEFAULT_PATH
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    try:
        row = append_pointer(conn, kind, ref, cube_id, extra)
        conn.commit()
        return row
    finally:
        conn.close()


def enabled():
    return (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in _ON


def _sid(ev):
    s = str(ev or "").strip()
    return s.split("::")[-1] if s else ""


def _empty():
    return {"query": "", "search_as": "", "msg_ref": "", "tier": "1", "retr": {}, "top": [], "drops": []}


def _bag(create):
    if not enabled():
        return None
    bag = _TURN.get()
    if bag is None and create:
        bag = _empty()
        _TURN.set(bag)
    return bag


def begin(query="", search_as="", msg_ref="", tier="1"):
    """Start a turn bag. Replaces any bag already on this context."""
    if not enabled():
        return
    try:
        sa = search_as
        if isinstance(sa, (list, tuple)):
            sa = " ".join(str(x) for x in sa if x)
        bag = _empty()
        bag["query"] = str(query or "")[:80]
        bag["search_as"] = str(sa or "")[:80]
        bag["msg_ref"] = str(msg_ref or "")[:80]
        bag["tier"] = str(tier or "1")[:20]
        _TURN.set(bag)
    except Exception:
        return


def note_retrieval(sem, words):
    """Stash vector and FTS ranks already produced by hybrid(). No new search.

    This path has one bm25 score and one cosine, so bm25_q / s_q are filled
    and bm25_a / s_a stay empty.
    """
    if not enabled():
        return
    try:
        bag = _bag(True)
        if bag is None:
            return
        retr = bag.setdefault("retr", {})
        if len(retr) > 200:
            return
        for r, item in enumerate(sem or []):
            try:
                eid, score = item[0], float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            sid = _sid(eid)
            if not sid:
                continue
            row = retr.setdefault(sid, {})
            prev = row.get("vec_rank")
            if prev is None or (r + 1) < prev:
                row["vec_rank"] = r + 1
            prev_s = row.get("s_q")
            if prev_s is None or score > prev_s:
                row["s_q"] = score
        for r, item in enumerate(words or []):
            try:
                eid, score = item[0], float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            sid = _sid(eid)
            if not sid:
                continue
            row = retr.setdefault(sid, {})
            prev = row.get("fts_rank")
            if prev is None or (r + 1) < prev:
                row["fts_rank"] = r + 1
                row["bm25_q"] = score
    except Exception:
        return


def note_fused(fused, pre=None, query="", search_as=""):
    """Top 10 fused rows. rrf is the pre-weight score, final_score the returned one."""
    if not enabled():
        return
    try:
        bag = _bag(True)
        if bag is None:
            return
        if query and not bag.get("query"):
            bag["query"] = str(query)[:80]
        if search_as and not bag.get("search_as"):
            sa = search_as
            if isinstance(sa, (list, tuple)):
                sa = " ".join(str(x) for x in sa if x)
            bag["search_as"] = str(sa)[:80]
        if not bag.get("tier"):
            bag["tier"] = "1"
        pre_map = {}
        for item in pre or []:
            try:
                pre_map[_sid(item[0])] = float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
        retr = bag.get("retr") or {}
        rows = []
        for item in list(fused or [])[:10]:
            try:
                eid, score = item[0], float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            sid = _sid(eid)
            if not sid:
                continue
            src = retr.get(sid) or {}
            rows.append({
                "ev": sid,
                "fts_rank": src.get("fts_rank"),
                "bm25_q": src.get("bm25_q"),
                "bm25_a": src.get("bm25_a"),
                "s_q": src.get("s_q"),
                "s_a": src.get("s_a"),
                "vec_rank": src.get("vec_rank"),
                "rrf": pre_map.get(sid, score),
                "final_score": score,
            })
        bag["top"] = rows
    except Exception:
        return


def note_drop(ev, reason):
    if not enabled():
        return
    try:
        sid = _sid(ev)
        if not sid:
            return
        bag = _bag(True)
        if bag is None:
            return
        for row in bag["drops"]:
            if row.get("ev") == sid and row.get("drop") == reason:
                return
        bag["drops"].append({"ev": sid, "drop": reason})
    except Exception:
        return


def note_removed(before, after, reason):
    """Events present in before and absent from after."""
    if not enabled():
        return
    try:
        kept = set()
        for f in after or []:
            if isinstance(f, dict):
                sid = _sid(f.get("ev"))
                if sid:
                    kept.add(sid)
        for f in before or []:
            if not isinstance(f, dict):
                continue
            sid = _sid(f.get("ev"))
            if sid and sid not in kept:
                note_drop(sid, reason)
    except Exception:
        return


def _jsonl_path():
    return (os.environ.get("SKV_SIGNAL_LOG_PATH") or "").strip() or _JSONL_PATH


def _max_bytes():
    try:
        return int(os.environ.get("SKV_SIGNAL_LOG_MAX") or _DEFAULT_MAX)
    except (TypeError, ValueError):
        return _DEFAULT_MAX


def _rotate(path):
    try:
        if os.path.isfile(path) and os.path.getsize(path) >= _max_bytes():
            os.replace(path, path + ".1")
    except Exception:
        return


def flush():
    """Append the turn line. Returns False when off, empty, or the directory is missing."""
    if not enabled():
        return False
    try:
        bag = _TURN.get()
        _TURN.set(None)
        if not bag:
            return False
        line = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "msg_ref": bag.get("msg_ref") or "",
            "query": (bag.get("query") or "")[:80],
            "search_as": (bag.get("search_as") or "")[:80],
            "tier": bag.get("tier") or "1",
            "list": list(bag.get("top") or []) + list(bag.get("drops") or []),
        }
        path = _jsonl_path()
        parent = os.path.dirname(path)
        if not parent or not os.path.isdir(parent):
            return False
        _rotate(path)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
        return True
    except Exception:
        return False
