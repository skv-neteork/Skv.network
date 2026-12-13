"""T93-LINKS: online-learned links between memory hits (co-occurrence, same, newer, wrong).

The agent marks hits it used in the existing `used_ids` field (no new required fields):
  m2 / +m2   used (plus; "+" additionally expands the hit as before)
  -m3        noise: slightly downweights the row and the link that pulled it
  m2~m5      same fact: strong immediate link
  m5>m2      m5 is newer than m2: m2 is hidden from hits once m5 is known
  m3x        wrong hit: dropped from hits
  found:ev   the event that finally answered the query: learns query tokens + boost
Bad tokens are ignored silently. Everything is fail-soft: no exception reaches the agent.
Table memory_links lives in the user's shelf db (works with one-file or split layouts).
"""
import json
import os
import re
import sqlite3
import time

W_CAP = 0.50          # max net boost
W_FLOOR = -0.30       # min net penalty
CO_STEP = 0.05        # per joint plus
SAME_STEP = 0.15      # m2~m5, immediate
MINUS_ROW = -0.03     # -mN on the row itself
MINUS_LINK = -0.15    # -mN on the link that pulled it
FOUND_ROW = 0.10      # found:<ev> boost on the event itself
CO_ACTIVE_HITS = 2    # co-occurrence links act from this many joint hits
RANK_SCALE = 4.0      # rrf *= 1 + RANK_SCALE * weight (clamped)
SELF = "__self__"
WRONG = "__wrong__"
MAX_TOKENS = 24
MAX_PLUS_PAIRS = 6    # at most 6 ids -> 15 co pairs per turn

_SID = r"[a-z]{1,2}\d{1,4}"
_RE_PLUS = re.compile(r"^\+?(" + _SID + r")$", re.I)
_RE_MINUS = re.compile(r"^-(" + _SID + r")$", re.I)
_RE_SAME = re.compile(r"^(" + _SID + r")~(" + _SID + r")$", re.I)
_RE_NEWER = re.compile(r"^(" + _SID + r")>(" + _SID + r")$", re.I)
_RE_WRONG = re.compile(r"^(" + _SID + r")x$", re.I)
_RE_FOUND = re.compile(r"^found:(\S{1,200})$", re.I)
_RE_EXPAND_EV = re.compile(r"^\+(ev:\S+)$", re.I)


def enabled():
    return (os.environ.get("SKV_LINKS_V1", "1") or "1").strip().lower() not in ("0", "off", "false", "no")


def _canon(eid):
    s = str(eid or "").strip()
    if s.startswith("ev:"):
        s = s[3:].strip()
    return s.split("::")[-1] if "::" in s else s


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _clamp(w):
    return max(W_FLOOR, min(W_CAP, float(w)))


def _tokens(raw):
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        text = str(raw).strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except Exception:
                return []
        else:
            items = re.split(r"[\s,;]+", text)
    out = []
    for one in items or []:
        tok = str(one or "").strip()
        if tok:
            out.append(tok)
        if len(out) >= MAX_TOKENS:
            break
    return out


def parse_marks(raw_used_ids):
    """used_ids -> {plus, minus, same, newer, wrong, found, expand}; unknown tokens are dropped."""
    res = {"plus": [], "minus": [], "same": [], "newer": [], "wrong": [], "found": [], "expand": []}
    try:
        for tok in _tokens(raw_used_ids):
            m = _RE_SAME.match(tok)
            if m:
                res["same"].append((m.group(1).lower(), m.group(2).lower()))
                continue
            m = _RE_NEWER.match(tok)
            if m:
                res["newer"].append((m.group(1).lower(), m.group(2).lower()))
                continue
            m = _RE_MINUS.match(tok)
            if m:
                res["minus"].append(m.group(1).lower())
                continue
            m = _RE_WRONG.match(tok)
            if m:
                res["wrong"].append(m.group(1).lower())
                continue
            m = _RE_FOUND.match(tok)
            if m:
                res["found"].append(m.group(1))
                continue
            m = _RE_EXPAND_EV.match(tok)
            if m:
                res["expand"].append(m.group(1))
                continue
            m = _RE_PLUS.match(tok)
            if m:
                sid = m.group(1).lower()
                res["plus"].append(sid)
                if tok.startswith("+"):
                    res["expand"].append(sid)
        for k in ("plus", "minus", "wrong", "found", "expand"):   # dedupe, keep order
            res[k] = list(dict.fromkeys(res[k]))
    except Exception:
        pass
    return res


def _open(uid, path=None, write=False):
    """Connection to the shelf db that holds (or will hold) memory_links; None when unavailable."""
    try:
        t_sec = 0.15 if write else 0.03
        if path:
            if not write and not os.path.exists(path):
                return None
            c = sqlite3.connect(path, timeout=t_sec)
        else:
            from app import shelves
            c = shelves.connect(uid)
        if c is not None:
            try:
                c.execute("PRAGMA busy_timeout=%d" % int(t_sec * 1000))
            except Exception:
                pass
        return c
    except Exception:
        return None


def ensure_schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_links ("
        "id_a TEXT NOT NULL, id_b TEXT NOT NULL, topic TEXT NOT NULL DEFAULT 'general', "
        "kind TEXT NOT NULL, weight REAL NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0, "
        "updated_at TEXT, PRIMARY KEY (id_a, id_b, topic, kind))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_links_a ON memory_links(id_a)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_links_b ON memory_links(id_b)")


def _has_table(conn):
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_links'").fetchone() is not None
    except sqlite3.Error:
        return False


def _bump(conn, a, b, topic, kind, delta=0.0, hit=1, set_weight=None):
    row = conn.execute(
        "SELECT weight, hits FROM memory_links WHERE id_a=? AND id_b=? AND topic=? AND kind=?",
        (a, b, topic, kind),
    ).fetchone()
    now = _now()
    if row is None:
        w = _clamp(set_weight if set_weight is not None else delta)
        conn.execute(
            "INSERT INTO memory_links(id_a,id_b,topic,kind,weight,hits,updated_at) VALUES (?,?,?,?,?,?,?)",
            (a, b, topic, kind, w, hit, now),
        )
    else:
        w = _clamp(set_weight if set_weight is not None else float(row[0]) + delta)
        conn.execute(
            "UPDATE memory_links SET weight=?, hits=hits+?, updated_at=? WHERE id_a=? AND id_b=? AND topic=? AND kind=?",
            (w, hit, now, a, b, topic, kind),
        )


def _resolve_event(conn, ev):
    """found:<ev> -> canonical id (exact id or ::-suffix match in event_metadata, else as given)."""
    ev = _canon(ev)
    try:
        r = conn.execute(
            "SELECT event_id FROM event_metadata WHERE event_id=? OR event_id LIKE ? LIMIT 1",
            (ev, "%::" + ev),
        ).fetchone()
        if r:
            return _canon(r[0])
    except sqlite3.Error:
        pass
    return ev


def apply_marks(uid, session_id, topic, marks, query_text="", search_as="", path=None, old_map=None):
    """Resolve mN through the previous turn's id map and update memory_links. Returns counters."""
    done = {"co": 0, "same": 0, "newer": 0, "wrong": 0, "minus": 0, "found": 0}
    conn = None
    try:
        if not isinstance(marks, dict):
            marks = parse_marks(marks)
        if not any(marks.get(k) for k in ("plus", "minus", "same", "newer", "wrong", "found")):
            return done
        if old_map is None:
            from app.ctx_v2 import load_map
            old_map = load_map(session_id or "", None) or {}
        work_map = dict(old_map)
        topic = (topic or "general").strip() or "general"

        conn = _open(uid, path, write=True)
        if conn is None:
            return done
        ensure_schema(conn)

        # Assign temporary mN ids to found:<ev> items so marks like "found:ev1 m5>m2" or "m2~m5" work in one turn
        max_idx = 0
        for k in work_map:
            m = re.match(r"^m(\d+)$", str(k), re.I)
            if m:
                max_idx = max(max_idx, int(m.group(1)))
        for ev in marks.get("found", []):
            e = _resolve_event(conn, ev)
            if not e:
                continue
            _bump(conn, e, SELF, topic, "co", delta=FOUND_ROW, hit=0)
            done["found"] += 1
            if e not in {_canon(v) for v in work_map.values()}:
                max_idx += 1
                work_map["m%d" % max_idx] = e
            if topic != "general":
                try:
                    from app import topics as _tp
                    _tp.ensure_schema(conn)
                    _tp.learn_topics(uid, " ".join(p for p in (query_text, search_as) if p), [topic], conn)
                except Exception:
                    pass

        def res(sid):
            eid = work_map.get(sid)
            if not eid or str(eid).startswith(("l1:", "l2:")):
                return ""
            return _canon(eid)

        plus = [x for x in dict.fromkeys(res(s) for s in marks.get("plus", [])) if x][:MAX_PLUS_PAIRS]
        for i in range(len(plus)):
            for j in range(i + 1, len(plus)):
                a, b = sorted((plus[i], plus[j]))
                _bump(conn, a, b, topic, "co", delta=CO_STEP)
                done["co"] += 1
        for s1, s2 in marks.get("same", []):
            a, b = sorted((res(s1), res(s2)))
            if a and b and a != b:
                _bump(conn, a, b, topic, "~", delta=SAME_STEP)
                done["same"] += 1
        for sn, so in marks.get("newer", []):
            new, old = res(sn), res(so)
            if new and old and new != old:
                _bump(conn, new, old, topic, ">", set_weight=0.0)
                done["newer"] += 1
        for s in marks.get("wrong", []):
            e = res(s)
            if e:
                _bump(conn, e, WRONG, topic, "x", set_weight=W_FLOOR)
                done["wrong"] += 1
        shown = {_canon(v) for v in work_map.values()}
        for s in marks.get("minus", []):
            e = res(s)
            if not e:
                continue
            _bump(conn, e, SELF, topic, "co", delta=MINUS_ROW, hit=0)
            rows = conn.execute(
                "SELECT id_a, id_b, topic, kind, weight FROM memory_links "
                "WHERE (id_a=? OR id_b=?) AND kind IN ('co','~') AND id_b<>?",
                (e, e, SELF),
            ).fetchall()
            for a, b, tp, kind, w in rows:
                partner = b if a == e else a
                if partner in shown and partner != e:   # the link that (plausibly) pulled it
                    conn.execute(
                        "UPDATE memory_links SET weight=?, updated_at=? WHERE id_a=? AND id_b=? AND topic=? AND kind=?",
                        (_clamp(float(w) + MINUS_LINK), _now(), a, b, tp, kind),
                    )
            done["minus"] += 1
        conn.commit()
    except Exception:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
    return done


def _cid(c):
    return _canon(c.get("full_eid") or c.get("event_id") or c.get("ev") or "")


def adjust_candidates(uid, candidates, topic, path=None):
    """Hide superseded (>) and wrong (x) rows, attach net weight as `_lw` (boost/penalty) to copies.

    Cheap: no write, no ML, one indexed read. Returns the input list unchanged on any problem.
    """
    cands = list(candidates or [])
    if not cands or not enabled():
        return cands
    conn = None
    try:
        conn = _open(uid, path, write=False)
        if conn is None or not _has_table(conn):
            return cands
        topic = (topic or "general").strip() or "general"
        ids = [i for i in dict.fromkeys(_cid(c) for c in cands) if i]
        if not ids:
            return cands
        rows = []
        for i in range(0, len(ids), 200):
            part = ids[i:i + 200]
            q = ",".join("?" * len(part))
            rows += conn.execute(
                "SELECT id_a, id_b, topic, kind, weight, hits FROM memory_links "
                "WHERE id_a IN (%s) OR id_b IN (%s)" % (q, q), part + part,
            ).fetchall()
        if not rows:
            return cands
        pool = set(ids)
        topics_ok = (topic, "general")
        wrong = {a for a, b, tp, kind, w, h in rows if kind == "x" and a in pool}
        hidden = set()
        for a, b, tp, kind, w, h in rows:
            if kind == ">" and b in pool and a not in wrong and a != b:
                if a in pool or _event_exists(conn, a):
                    hidden.add(b)
        lw = {}
        for a, b, tp, kind, w, h in rows:
            if tp not in topics_ok or kind not in ("co", "~"):
                continue
            if b == SELF:
                if a in pool:
                    lw[a] = lw.get(a, 0.0) + float(w)
                continue
            active = float(w) > 0 and (kind == "~" or int(h) >= CO_ACTIVE_HITS)
            if active and a in pool and b in pool and a not in wrong | hidden and b not in wrong | hidden:
                lw[a] = lw.get(a, 0.0) + float(w)
                lw[b] = lw.get(b, 0.0) + float(w)
        out = []
        for c in cands:
            cid = _cid(c)
            if cid in wrong or cid in hidden:
                continue
            out.append(dict(c, _lw=_clamp(lw.get(cid, 0.0))))
        return out
    except Exception:
        return cands
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def _event_exists(conn, eid):
    try:
        return conn.execute(
            "SELECT 1 FROM event_metadata WHERE event_id=? OR event_id LIKE ? LIMIT 1", (eid, "%::" + eid)
        ).fetchone() is not None
    except sqlite3.Error:
        return False


def rank_factor(lw):
    """Multiplier for the RRF score of a candidate with net link weight lw."""
    try:
        return max(0.1, 1.0 + RANK_SCALE * float(lw or 0.0))
    except Exception:
        return 1.0


def adjust_rows(uid, rows, topic, path=None):
    """v1 ctx lists: same filtering, then boosted rows first / penalized rows last (stable); no _lw leaks."""
    try:
        adj = adjust_candidates(uid, rows, topic, path=path)
        if adj is rows or not adj or "_lw" not in adj[0]:
            return list(rows or []) if adj is rows else adj
        pos = [r for r in adj if r.get("_lw", 0) > 0]
        mid = [r for r in adj if r.get("_lw", 0) == 0]
        neg = [r for r in adj if r.get("_lw", 0) < 0]
        out = pos + mid + neg
        for r in out:
            r.pop("_lw", None)
        return out
    except Exception:
        return list(rows or [])


def decay_stale(uid, days=30, factor=0.85, path=None):
    """Multiply weights of co / ~ rows not touched for `days` by `factor` (> and x never decay). Returns rows changed."""
    conn = None
    try:
        conn = _open(uid, path, write=True)
        if conn is None or not _has_table(conn):
            return 0
        cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - days * 86400))
        cur = conn.execute(
            "UPDATE memory_links SET weight = weight * ? WHERE kind IN ('co','~') AND (updated_at IS NULL OR updated_at < ?)",
            (float(factor), cutoff),
        )
        n = cur.rowcount or 0
        conn.commit()
        return n
    except Exception:
        return 0
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
