"""T93-M1: per-turn overhead metrics (additive, never raises, adds nothing to turn responses)."""
import json
import os
import re
import sqlite3
import time

_DDL = (
    "CREATE TABLE IF NOT EXISTS turn_overhead_log ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, user_id TEXT NOT NULL, "
    "session_id TEXT DEFAULT '', via TEXT DEFAULT 'mcp', compact INTEGER DEFAULT 0, "
    "turn_mode TEXT DEFAULT 'work', topic TEXT DEFAULT 'general', "
    "in_overhead_chars INTEGER DEFAULT 0, out_overhead_chars INTEGER DEFAULT 0, "
    "total_overhead_chars INTEGER DEFAULT 0, ctx_shown INTEGER DEFAULT 0, ctx_used INTEGER DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS ix_turn_ovh_ts ON turn_overhead_log(ts)",
)
_READY = set()
_IN_FIELDS = ("search_as", "note", "used_ids", "duty", "profile")


def _path(db=None):
    from app.ctx_v2 import _metrics_path
    return _metrics_path(db)


def _conn(db=None):
    path = _path(db)
    c = sqlite3.connect(path, timeout=0.05)
    try:
        c.execute("PRAGMA busy_timeout=50")
        c.execute("PRAGMA synchronous=OFF")
        if path not in _READY:
            try:
                c.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass
            for q in _DDL:
                c.execute(q)
            c.commit()
            _READY.add(path)
    except Exception:
        c.close()
        raise
    return c


def _flen(v):
    if v is None or v is False:
        return 0
    if isinstance(v, str):
        s = v.strip()
        return 0 if s in ("", "-") else len(v)
    try:
        return len(json.dumps(v, ensure_ascii=False))
    except Exception:
        return len(str(v))


def _used_ids(v):
    if not v:
        return set()
    if isinstance(v, (list, tuple, set)):
        toks = [str(x) for x in v]
    else:
        toks = re.split(r"[\s,;]+", str(v))
    out = set()
    for t in toks:
        t = t.strip().lower()
        if not t or t == "-":
            continue
        if t.startswith("-"):
            continue
        if t.endswith("x") and re.match(r"^[a-z]{1,2}\d{1,4}x$", t):
            continue
        if "~" in t or ">" in t:
            for part in re.split(r"[~>]", t):
                p = part.strip().lstrip("+")
                if p:
                    out.add(p)
            continue
        t = t.lstrip("+")
        if t:
            out.add(t)
    return out


def _ctx_shown(resp):
    if not isinstance(resp, dict):
        return 0
    m = resp.get("memory")
    if isinstance(m, dict) and m.get("shown") is not None:
        try:
            return int(m.get("shown") or 0)
        except Exception:
            return 0
    f = resp.get("facts")
    return len(f) if isinstance(f, (list, tuple)) else 0


def record_turn(user_id, session_id, via, compact, turn_mode, topic, req_meta, resp_obj, draft_len=0, db=None):
    """Insert one row. Never raises, never blocks the turn."""
    try:
        req_meta = req_meta or {}
        resp = resp_obj
        if isinstance(resp, (str, bytes)):
            out_len = len(resp)
            try:
                resp = json.loads(resp)
            except Exception:
                resp = None
        else:
            out_len = len(json.dumps(resp_obj, ensure_ascii=False))
        in_n = sum(_flen(req_meta.get(k)) for k in _IN_FIELDS)
        has_echo = isinstance(resp, dict) and not compact and bool(resp.get("saved")) and any(
            isinstance(resp.get(k), str) and resp.get(k) for k in ("draft", "answer", "echo")
        )
        echo_n = int(draft_len or 0) if has_echo else 0
        out_n = max(0, out_len - echo_n)
        mode_val = str(turn_mode or "").strip()
        if not mode_val or mode_val == "work":
            if isinstance(resp, dict) and resp.get("mode"):
                mode_val = str(resp.get("mode"))
            else:
                mode_val = "work"
        row = (
            int(time.time()), str(user_id or "?"), str(session_id or ""), str(via or "mcp"), 1 if compact else 0,
            mode_val, str(topic or "general"),
            in_n, out_n, in_n + out_n, _ctx_shown(resp), len(_used_ids(req_meta.get("used_ids"))),
        )
        c = _conn(db)
        try:
            c.execute(
                "INSERT INTO turn_overhead_log(ts,user_id,session_id,via,compact,turn_mode,topic,"
                "in_overhead_chars,out_overhead_chars,total_overhead_chars,ctx_shown,ctx_used) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        pass


def _pct(vals, p):
    if not vals:
        return 0
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p * (len(s) - 1))))]


def _agg(rows):
    tot = [r[2] for r in rows]
    shown = sum(r[3] for r in rows)
    used = sum(r[4] for r in rows)
    n = len(rows)
    return {
        "n": n,
        "mean_in": round(sum(r[0] for r in rows) / n, 1) if n else 0,
        "mean_out": round(sum(r[1] for r in rows) / n, 1) if n else 0,
        "mean_total": round(sum(tot) / n, 1) if n else 0,
        "p50_total": _pct(tot, 0.5),
        "p95_total": _pct(tot, 0.95),
        "context_utilization": round(used / shown, 3) if shown else 0.0,
    }


def summary(user_id, days=7, db=None):
    """Mean/p50/p95 overhead and context utilization, split by compact and via. Returns {} on error."""
    try:
        since = int(time.time() - float(days or 7) * 86400)
        c = _conn(db)
        try:
            rows = c.execute(
                "SELECT in_overhead_chars,out_overhead_chars,total_overhead_chars,ctx_shown,ctx_used,compact,via "
                "FROM turn_overhead_log WHERE user_id=? AND ts>=?", (str(user_id or "?"), since)).fetchall()
        finally:
            c.close()
        out = dict(_agg([r[:5] for r in rows]))
        out["days"] = days
        out["by_compact"] = {str(k): _agg([r[:5] for r in rows if r[5] == k]) for k in (0, 1)}
        out["by_via"] = {v: _agg([r[:5] for r in rows if r[6] == v]) for v in sorted({r[6] for r in rows})}
        return out
    except Exception:
        return {}
