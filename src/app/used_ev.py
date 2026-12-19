"""Which delivered facts the answer actually used.

used_ev_log is created on the connection that is passed in.
delivered is a JSON list of ids and starts with used NULL.
A failure here never raises into the turn.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3

_TOK = re.compile(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9_]{4,}")
_STOP = {
    "about", "after", "again", "which", "there", "their", "would", "could", "should",
    "these", "those", "other", "where", "while", "because", "before", "through",
    "during", "without", "within", "something", "anything", "everything", "another",
    "очень", "когда", "чтобы", "этого", "этой", "этом", "только", "можно", "нужно",
    "после", "перед", "между", "также", "тоже", "будет", "были", "было", "есть",
}


def _bare(ev):
    s = str(ev or "").strip()
    return s.split("::")[-1] if s else ""


def _tokens(text):
    out = []
    for w in _TOK.findall(text or ""):
        lw = w.lower()
        if len(lw) >= 5 and lw not in _STOP:
            out.append(lw)
    return out


def _fact_ev(fact):
    if isinstance(fact, str):
        return _bare(fact), ""
    if not isinstance(fact, dict):
        return "", ""
    ev = _bare(fact.get("ev") or fact.get("id") or fact.get("event_id") or "")
    text = str(fact.get("text") or fact.get("fact") or fact.get("summary") or "")
    return ev, text


def _id_set(raw):
    if raw is None or raw == "":
        return set()
    if isinstance(raw, (list, tuple, set)):
        return {_bare(x) for x in raw if _bare(x)}
    return {_bare(x) for x in re.split(r"[,|\s]+", str(raw)) if _bare(x)}


def match_used(answer, facts, used_fact_ids=None):
    """Ids whose text shares >=2 rare words (len>=5) with the answer, or an explicit id."""
    try:
        text = str(answer or "")
        low = text.lower()
        aw = set(_tokens(text))
        wanted = _id_set(used_fact_ids)
        used, seen = [], set()
        for fact in facts or []:
            ev, body = _fact_ev(fact)
            if not ev or ev in seen:
                continue
            hit = False
            if ev in wanted or _bare(ev) in wanted:
                hit = True
            if ev.lower() in low or ("[ev:%s]" % ev) in low:
                hit = True
            if len(aw & set(_tokens(body))) >= 2:
                hit = True
            if hit:
                seen.add(ev)
                used.append(ev)
        return used
    except Exception:
        return []


def _ensure(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS used_ev_log ("
        "turn_ref TEXT PRIMARY KEY, delivered TEXT, used TEXT, facts TEXT)"
    )


def log_delivered(conn, turn_ref, facts):
    """Store delivered ids (used stays NULL). Empty facts and a null conn are ignored."""
    try:
        if conn is None or not str(turn_ref or "").strip():
            return
        ids, stored, seen = [], [], set()
        for fact in facts or []:
            ev, body = _fact_ev(fact)
            if not ev or ev in seen:
                continue
            seen.add(ev)
            ids.append(ev)
            stored.append({"ev": ev, "text": body})
        _ensure(conn)
        payload_ids = json.dumps(ids, separators=(",", ":"))
        payload_facts = json.dumps(stored, separators=(",", ":"), ensure_ascii=False)
        conn.execute(
            "INSERT INTO used_ev_log(turn_ref, delivered, used, facts) VALUES(?, ?, NULL, ?) "
            "ON CONFLICT(turn_ref) DO UPDATE SET delivered=excluded.delivered, facts=excluded.facts",
            (str(turn_ref), payload_ids, payload_facts),
        )
        conn.commit()
    except Exception:
        return


def log_used(conn, turn_ref, answer, used_fact_ids=None):
    """Fill used for a turn that was already delivered. Never raises."""
    try:
        if conn is None or not str(turn_ref or "").strip():
            return
        if not str(answer or "").strip():
            return
        _ensure(conn)
        row = conn.execute(
            "SELECT facts FROM used_ev_log WHERE turn_ref=?", (str(turn_ref),)
        ).fetchone()
        if not row:
            return
        try:
            facts = json.loads(row[0] or "[]")
        except Exception:
            facts = []
        used = match_used(answer, facts, used_fact_ids=used_fact_ids)
        conn.execute(
            "UPDATE used_ev_log SET used=? WHERE turn_ref=?",
            (json.dumps(used, separators=(",", ":")), str(turn_ref)),
        )
        conn.commit()
        try:
            from app.breadcrumbs import link as _link
            _link(conn, used, str(turn_ref), kind="usage")
        except Exception:
            pass
    except Exception:
        return


def _db_path():
    p = (os.environ.get("SKV_USED_EV_DB") or "").strip()
    if p:
        return p
    try:
        d = "/data/skv/metadata_store"
        if os.path.isdir(d):
            return os.path.join(d, "used_ev.db")
    except Exception:
        return ""
    return ""


def _with_db(fn):
    try:
        path = _db_path()
        if not path:
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, timeout=5)
        try:
            fn(conn)
        finally:
            conn.close()
    except Exception:
        return


def note_delivered(turn_ref, facts):
    """Delivery hook. No-ops when there is nowhere to write. Never raises."""
    def _run(conn):
        log_delivered(conn, turn_ref, facts)
    _with_db(_run)


def note_used(turn_ref, answer, used_fact_ids=None):
    """Answer/recap hook. Never raises."""
    def _run(conn):
        log_used(conn, turn_ref, answer, used_fact_ids=used_fact_ids)
    _with_db(_run)


_HIT_LINE = re.compile(r"\[(m\d+|f\d+)\s+ev:([^\]\s]+)")


def _ensure_hits(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS hit_map ("
        "session TEXT NOT NULL, short_id TEXT NOT NULL, event_id TEXT NOT NULL, "
        "turn_ref TEXT, PRIMARY KEY(session, short_id))"
    )


def _as_map(hits):
    """short id -> event id from a map, memory.hits lines, or {id, event_id} rows."""
    if isinstance(hits, dict):
        return {str(k): str(v) for k, v in hits.items() if str(k) and str(v)}
    out = {}
    for i, hit in enumerate(hits or [], 1):
        if isinstance(hit, dict):
            sid = str(hit.get("id") or hit.get("sid") or "").strip()
            eid = str(hit.get("event_id") or hit.get("ev") or "").strip()
            if eid and not sid:
                sid = "m%d" % i
            if sid and eid:
                out[sid] = eid
            continue
        found = _HIT_LINE.search(str(hit or ""))
        if found:
            out[found.group(1)] = found.group(2)
    return out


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
                items = re.split(r"[\s,]+", text)
        else:
            items = re.split(r"[\s,]+", text)
    out = []
    for one in items or []:
        tok = str(one or "").strip()
        if tok.startswith("+"):
            tok = tok[1:].strip()
        if tok:
            out.append(tok)
    return out


def note_turn_usage(session, turn_ref, used_ids, hits=None):
    """Remember this turn's m1/m2 map and write used_ids into used_ev_log and event_links.

    Resolves against the previous map first, then this turn's hits. An empty answer
    still writes. Never raises.
    """
    def _run(conn):
        current = _as_map(hits)
        tokens = _tokens(used_ids)
        if not current and not tokens:
            return
        _ensure(conn)
        _ensure_hits(conn)
        sess = str(session or "")
        prev = {}
        try:
            rows = conn.execute(
                "SELECT short_id, event_id FROM hit_map WHERE session=?", (sess,)
            ).fetchall()
            prev = {r[0]: r[1] for r in rows}
        except Exception:
            prev = {}
        resolved, seen = [], set()
        for tok in tokens:
            eid = prev.get(tok) or current.get(tok) or ""
            if not eid and tok not in prev and not re.fullmatch(r"[mf]\d+", tok):
                eid = tok
            eid = str(eid or "").strip()
            if not eid or eid in seen:
                continue
            seen.add(eid)
            resolved.append(eid)
        ref = str(turn_ref or sess or "turn")
        if resolved:
            row = conn.execute(
                "SELECT 1 FROM used_ev_log WHERE turn_ref=?", (ref,)
            ).fetchone()
            payload = json.dumps(resolved, separators=(",", ":"))
            if row:
                conn.execute(
                    "UPDATE used_ev_log SET used=? WHERE turn_ref=?", (payload, ref)
                )
            else:
                conn.execute(
                    "INSERT INTO used_ev_log(turn_ref, delivered, used, facts) VALUES(?,?,?,?)",
                    (ref, payload, payload, "[]"),
                )
            conn.commit()
            try:
                from app.breadcrumbs import link as _link
                _link(conn, resolved, ref, kind="usage")
            except Exception:
                pass
        for sid, eid in current.items():
            conn.execute(
                "INSERT INTO hit_map(session, short_id, event_id, turn_ref) VALUES(?,?,?,?) "
                "ON CONFLICT(session, short_id) DO UPDATE SET event_id=excluded.event_id, turn_ref=excluded.turn_ref",
                (sess, sid, eid, ref),
            )
        if current and not resolved:
            log_delivered(conn, ref, [{"ev": eid, "text": sid} for sid, eid in current.items()])
        conn.commit()
    _with_db(_run)
