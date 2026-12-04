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
