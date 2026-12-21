"""C10 duty close: one pending line, a deterministic draft, an explicit reject.

Drafts are built from draft_summary and recap lines already on the turn.
This module does not call a model, does not open the network, and does not
read /data/skv. An extractive clip is only the fallback when those lines
are absent.
"""
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter

L1_FORM = (
    'send your own text in l1_summary="<stages: done / decided / outcome>". '
    "l1_edit= also works. l1_ok and l1_action do not accept a stored draft. "
    "Omit source_event_ids and the server uses the frozen set."
)
L2_FORM = (
    'send your own text in l2_edit="<one headline per stage + open items>". '
    "l2_summary also works. l2_ok and l2_action do not accept a stored draft. "
    "Omit source_event_ids and the server uses the frozen set."
)
STATUS_FORM = "DONE, SNOOZE(N) with N from 1 to 50, or KEEP"
IGNORE_LIMIT = 5
COOLDOWN_K = 3
_SNOOZE = re.compile(r"^SNOOZE\((\d+)\)$", re.I)
_YES = {"1", "true", "yes", "on"}


def l1_due_line(pending, overdue=False):
    n = int(pending or 0)
    head = "L1 overdue (%d uncovered). " % n if overdue else "L1 due (%d uncovered). " % n
    return head + "Close with " + L1_FORM


def l2_due_line(pending):
    return "L2 due (%d). Close with " % int(pending or 0) + L2_FORM


def _yes(value):
    if value is True or value == 1:
        return True
    return str(value or "").strip().lower() in _YES


def extractive_draft(texts, level=1):
    parts = []
    for raw in texts or []:
        if isinstance(raw, dict):
            text = str(raw.get("fact") or raw.get("text") or raw.get("summary") or "")
        else:
            text = str(raw or "")
        text = " ".join(text.split())
        if text:
            parts.append(text)
    body = " | ".join(parts)[:500]
    if not body:
        return ""
    if int(level or 1) == 2:
        return ("Headlines: " + body)[:400]
    return ("Stages: " + body)[:800]


_EMPTY_WORD = re.compile(r"^(ok|okay|accepted|checking)\.?$", re.I)
_MARKERS = re.compile(r"\b(always|never|i work|my business|from now on)\b", re.I)
_GAP_S = 6 * 3600


def _toks(text):
    return re.findall(r"[a-z0-9]{3,}", (text or "").lower())


def _stem(text):
    return " ".join(_toks(text)[:6])


def _bow_cos(a, b):
    """Token cosine. No embedding model."""
    ta, tb = _toks(a), _toks(b)
    if not ta or not tb:
        return 0.0
    ca, cb = Counter(ta), Counter(tb)
    dot = sum(ca[k] * cb[k] for k in set(ca) | set(cb))
    na = sum(v * v for v in ca.values()) ** 0.5
    nb = sum(v * v for v in cb.values()) ** 0.5
    if not na or not nb:
        return 0.0
    return dot / (na * nb)


def _row_text(raw):
    if isinstance(raw, dict):
        return " ".join(str(raw.get("text") or raw.get("summary") or raw.get("draft_summary") or raw.get("answer") or "").split())
    return " ".join(str(raw or "").split())


def clean_draft_rows(rows):
    """Drop empty lines and near-duplicate neighbours. Keep the later line."""
    kept = []
    for raw in rows or []:
        text = _row_text(raw)
        if len(text) < 15 or _EMPTY_WORD.match(text):
            continue
        item = {"text": text, "ts": None, "session": "", "date": ""}
        if isinstance(raw, dict):
            item["session"] = str(raw.get("session") or "")
            item["date"] = str(raw.get("date") or "")
            try:
                item["ts"] = float(raw.get("ts"))
            except (TypeError, ValueError):
                item["ts"] = None
        if kept and (_bow_cos(kept[-1]["text"], text) > 0.85 or _stem(kept[-1]["text"]) == _stem(text)):
            kept[-1] = item
            continue
        kept.append(item)
    return kept


def deterministic_draft(rows, level=1, raw_chars=None):
    """L1 from cleaned draft lines. L2 is a date label plus the first sentence.

    Trim to about 6% only when raw_chars is set and the draft is longer than that.
    Short draft_summary lines are already the compression, so they are not shrunk
    further. No model call.
    """
    cleaned = clean_draft_rows(rows)
    if not cleaned:
        return ""
    if int(level or 1) == 2:
        lines = []
        for item in cleaned:
            label = item["date"] or item["session"] or "session"
            first = re.split(r"(?<=[.!?])\s", item["text"])[0]
            lines.append("[%s] %s" % (label, first))
        return "\n".join(lines)[:800]
    parts = []
    prev_ts = None
    stage = 1
    for item in cleaned:
        ts = item["ts"]
        if not parts:
            parts.append("Stage 1:")
        elif prev_ts is not None and ts is not None and ts - prev_ts >= _GAP_S:
            stage += 1
            parts.append("Stage %d:" % stage)
        if ts is not None:
            prev_ts = ts
        parts.append(item["text"])
    body = " ".join(parts)
    try:
        total = int(raw_chars or 0)
    except (TypeError, ValueError):
        total = 0
    if total > 40:
        cap = max(40, int(total * 0.06))
        if len(body) > cap:
            body = body[:cap].rstrip()
    if len(body) > 800:
        body = body[:800].rstrip()
    return body


def draft_text(texts, level=1, rows=None, raw_chars=None):
    """Deterministic draft. No network and no model."""
    if rows:
        out = deterministic_draft(rows, level, raw_chars=raw_chars)
        if out:
            return out
    return extractive_draft(texts, level)


def friction_line(ignored, pending=0):
    """Turn 1 is INFO, turn 2 is WARNING, turn 3+ adds the protocol error."""
    n = int(ignored or 1)
    try:
        pend = int(pending or 0)
    except (TypeError, ValueError):
        pend = 0
    action = "Close with " + L1_FORM
    if n <= 1:
        return "[INFO] " + action
    if n == 2:
        return "[WARNING] L1 overdue (%d). " % pend + action
    return "[WARNING] L1 overdue (%d). ERROR: PENDING_L1_CONFIRMATION. " % pend + action


def _our_l1_line(text):
    s = str(text or "")
    return "Close with" in s or "l1_action=" in s or s.startswith("[INFO]") or s.startswith("[WARNING]")


def _apply_friction(resp, line):
    due = resp.get("summary_due")
    if isinstance(due, dict) and _our_l1_line(due.get("l1")):
        due = dict(due)
        due["l1"] = line
        resp["summary_due"] = due
    out = []
    for d in resp.get("duties") or []:
        if isinstance(d, dict) and (d.get("id") == "l1_overdue" or _our_l1_line(d.get("do"))):
            item = dict(d)
            item["do"] = line
            item["close"] = line
            out.append(item)
        elif isinstance(d, str) and _our_l1_line(d):
            out.append(line)
        else:
            out.append(d)
    resp["duties"] = out


def _seal_mark(resp, show):
    seal = resp.get("seal")
    if not isinstance(seal, str) or "SKV" not in seal:
        return
    mark = "[L1 ✗]"
    if show:
        if mark not in seal:
            resp["seal"] = seal.rstrip() + " " + mark
        return
    resp["seal"] = seal.replace(" " + mark, "").replace(mark, "")


def l2_friction_line(ignored, pending=0):
    """Same steps as L1. The protocol error token stays PENDING_L1_CONFIRMATION."""
    n = int(ignored or 1)
    try:
        pend = int(pending or 0)
    except (TypeError, ValueError):
        pend = 0
    action = "Close with " + L2_FORM
    if n <= 1:
        return "[INFO] " + action
    if n == 2:
        return "[WARNING] L2 overdue (%d). " % pend + action
    return "[WARNING] L2 overdue (%d). ERROR: PENDING_L1_CONFIRMATION. " % pend + action


def _our_l2_line(text):
    s = str(text or "")
    return "l2_action=" in s or "l2_edit=" in s


def _apply_l2_friction(resp, line):
    """Rewrite only our L2 lines. A cube close line and the C6 ask stay."""
    due = resp.get("summary_due")
    if isinstance(due, dict) and _our_l2_line(due.get("l2")):
        due = dict(due)
        due["l2"] = line
        resp["summary_due"] = due
    out = []
    for d in resp.get("duties") or []:
        if isinstance(d, dict) and (d.get("id") == "l2_overdue" or _our_l2_line(d.get("do"))):
            item = dict(d)
            item["do"] = line
            item["close"] = line
            out.append(item)
        elif isinstance(d, str) and _our_l2_line(d):
            out.append(line)
        else:
            out.append(d)
    resp["duties"] = out


PROFILE_FORM = 'profile_fact: "yes"|"no"|"<text>"'
_FIRST = re.compile(r"\b(i|my|i'm|i've)\b", re.I)
_STRONG = re.compile(r"\b(i work|my business|from now on)\b", re.I)


def profile_fact_hit(user_message):
    """User message only. A bare 'always' is not enough.

    The caller passes the user line, never the agent draft. A hit is not a
    confirmed profile row.
    """
    raw = str(user_message or "")
    if "\n" in raw:
        return False
    text = " ".join(raw.split())
    if not text or text.endswith("?"):
        return False
    if _STRONG.search(text):
        return True
    return bool(_MARKERS.search(text) and _FIRST.search(text))


def loose_marker(user_message):
    """The old marker-only check. Kept so a fixture can show its precision."""
    text = " ".join(str(user_message or "").split())
    return bool(text) and bool(_MARKERS.search(text))


def profile_precision(lines, real_indexes):
    """Fixture score. real_indexes are the lines that are actually rules."""
    loose = [i for i, text in enumerate(lines or []) if loose_marker(text)]
    kept = [i for i, text in enumerate(lines or []) if profile_fact_hit(text)]
    real = set(real_indexes or [])
    good = sum(1 for i in kept if i in real)
    loose_good = sum(1 for i in loose if i in real)
    return {
        "loose": len(loose),
        "kept": len(kept),
        "real": len(real),
        "precision": (good / len(kept)) if kept else 0.0,
        "loose_precision": (loose_good / len(loose)) if loose else 0.0,
        "source": "profile_precision fixture",
    }


def profile_fact_offer(user_message):
    """One line: the closing form, then a short quote of the user line."""
    if not profile_fact_hit(user_message):
        return None
    clip = " ".join(str(user_message).split())[:80].replace('"', "'")
    return {"id": "profile_fact", "do": "%s | %s" % (PROFILE_FORM, clip)}


def keep_context(body, saved):
    """A summary accept must not drop facts or any other context already on the turn."""
    if not isinstance(body, dict):
        return body
    out = dict(body)
    if not isinstance(saved, dict):
        return out
    if saved.get("l1_error"):
        out["l1_error"] = saved["l1_error"]
    if saved.get("summary_due") and "summary_due" not in out:
        out["summary_due"] = saved["summary_due"]
    return out


def _sess(session):
    return (session or "s")[:80]


def _chain_id_of(ctx, chain_id=""):
    return str(chain_id or (ctx or {}).get("chain") or (ctx or {}).get("chain_id") or "").strip()


def _events_db_path(user, ctx):
    p = str((ctx or {}).get("events_db") or "").strip()
    if p and os.path.isfile(p):
        return p
    if user:
        try:
            from app.memory_v2 import db_path
            cand = db_path(user)
            if cand and os.path.isfile(cand):
                return cand
        except Exception:
            pass
    return ""


def _chain_scope_info(user, chain_id, ctx=None):
    """Resolve chain visibility via memory_lines.chain_scope(). None when unscoped."""
    ch = _chain_id_of(ctx, chain_id)
    if not ch or ch == "session":
        return None
    ev_db = _events_db_path(user, ctx)
    conn = None
    try:
        from app import memory_lines as _ml
        if ev_db:
            conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(ev_db), uri=True, timeout=3)
        sc = _ml.chain_scope(conn, None, user or "", ch)
        if sc is None:
            return None
        allowed_eids = set()
        for eid in (sc.get("allowed_event_ids") or set()):
            s = str(eid or "").strip()
            if s:
                allowed_eids.add(s)
                if "::" in s:
                    allowed_eids.add(s.split("::")[-1].strip())
        disallowed_eids = set()
        allowed_sum_ids = set()
        if conn is not None:
            try:
                tabs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "event_metadata" in tabs:
                    dis_rids = sc.get("disallowed_rowids") or set()
                    if dis_rids:
                        for rid, eid in conn.execute("SELECT rowid, event_id FROM event_metadata"):
                            if int(rid) in dis_rids and eid:
                                s = str(eid).strip()
                                disallowed_eids.add(s)
                                if "::" in s:
                                    disallowed_eids.add(s.split("::")[-1].strip())
                if "summary_l1" in tabs:
                    l1c = {r[1] for r in conn.execute("PRAGMA table_info(summary_l1)")}
                    ch_col = "chain_id" if "chain_id" in l1c else "''"
                    for rid, sid, fr, to, rch in conn.execute(
                        "SELECT rowid, session_id, from_rowid, to_rowid, %s FROM summary_l1" % ch_col
                    ):
                        if sc["summary_visible"]("l1", sid, fr, to, rch):
                            allowed_sum_ids.add("l1_%s" % rid)
                            if sid:
                                allowed_sum_ids.add(str(sid))
                if "summary_l2_blocks" in tabs:
                    l2c = {r[1] for r in conn.execute("PRAGMA table_info(summary_l2_blocks)")}
                    ch_col = "chain_id" if "chain_id" in l2c else "''"
                    pk_col = "period_key" if "period_key" in l2c else "''"
                    fr_col = "from_rowid" if "from_rowid" in l2c else "NULL"
                    for rid, src, pk, fr, to, rch in conn.execute(
                        "SELECT rowid, source, %s, %s, to_rowid, %s FROM summary_l2_blocks" % (pk_col, fr_col, ch_col)
                    ):
                        skey = "%s:%s" % (src or "", pk or "")
                        if sc["summary_visible"]("l2", skey, fr, to, rch):
                            allowed_sum_ids.add("l2_%s" % rid)
                            if pk:
                                allowed_sum_ids.add(str(pk))
            except Exception:
                pass
        return {
            "chain_id": ch,
            "is_primary": bool(sc.get("is_primary")),
            "has_ev_db": bool(conn is not None),
            "allowed_eids": allowed_eids,
            "disallowed_eids": disallowed_eids,
            "allowed_sum_ids": allowed_sum_ids,
            "row_visible": sc["row_visible"],
            "summary_visible": sc["summary_visible"],
        }
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _scoped_sess(session, chain_id="", scope=None):
    base = _sess(session)
    ch = str(chain_id or (scope or {}).get("chain_id") or "").strip()
    if not ch or ch == "session":
        return base
    if scope is not None and scope.get("is_primary"):
        return base
    if scope is None:
        try:
            from app import board as _bd
            if _bd.is_primary_chain("", ch):
                return base
        except Exception:
            pass
    return ("%s::%s" % (base[:40], ch[:36]))[:80]


def _eid_allowed(eid, scope):
    if not scope:
        return True
    s = str(eid or "").strip()
    if not s:
        return True
    bare = s.split("::")[-1].strip() if "::" in s else s
    if s in scope["disallowed_eids"] or bare in scope["disallowed_eids"]:
        return False
    if bare.startswith(("l1_", "l2_")) or s.startswith(("l1_", "l2_")):
        if scope["has_ev_db"]:
            return (s in scope["allowed_sum_ids"]) or (bare in scope["allowed_sum_ids"])
        return scope["is_primary"]
    if scope["has_ev_db"]:
        return (s in scope["allowed_eids"]) or (bare in scope["allowed_eids"])
    return True


def _filter_ids_for_scope(ids, scope):
    if not scope:
        return ids
    return [eid for eid in (ids or []) if _eid_allowed(eid, scope)]


def _filter_rows_for_scope(rows, scope):
    if not scope:
        return rows
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            rch = r.get("chain_id")
            if rch not in (None, "") and not scope["row_visible"](rch):
                continue
            eid = str(r.get("event_id") or r.get("ev") or "").strip()
            if eid:
                if not _eid_allowed(eid, scope):
                    continue
            elif not scope["is_primary"] and not r.get("_current_turn"):
                continue
            out.append(r)
        else:
            if scope["is_primary"]:
                out.append(r)
    return out


def _filter_texts_for_scope(texts, scope, from_facts=False):
    if not scope:
        return texts
    out = []
    for t in texts or []:
        if isinstance(t, dict):
            rch = t.get("chain_id")
            if rch not in (None, "") and not scope["row_visible"](rch):
                continue
            eid = str(t.get("ev") or t.get("event_id") or "").strip()
            if eid:
                if not _eid_allowed(eid, scope):
                    continue
            elif from_facts and not scope["is_primary"]:
                continue
            out.append(t)
        else:
            if from_facts and not scope["is_primary"]:
                continue
            out.append(t)
    return out


def _id_list(raw):
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = re.split(r"[,\s]+", str(raw))
    out = []
    for part in parts:
        s = str(part or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _first_line(text):
    raw = str(text or "").strip()
    if not raw:
        return ""
    line = " ".join(raw.splitlines()[0].split())
    if len(line) < 15 or _EMPTY_WORD.match(line):
        return ""
    return line


def _line_id(kind, text):
    digest = hashlib.sha1(" ".join(str(text).split()).encode("utf-8", "replace")).hexdigest()[:12]
    return "%s-%s" % (kind, digest)


def _num_ts(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def note_line(db, user, session, event_id, kind, text, ts=None, date=""):
    """Store one draft or recap line on the turn-pack sidecar. No /data/skv."""
    if not db:
        return
    line = _first_line(text)
    if not line:
        return
    kind = "recap" if str(kind or "") == "recap" else "draft"
    eid = str(event_id or "").strip() or _line_id(kind, line)
    ts_v = _num_ts(ts)
    if ts_v is None:
        ts_v = 0.0
    try:
        c = _db(db)
        try:
            c.execute(
                "INSERT INTO tp_draft_line(user_key, session, event_id, ts, kind, text, date) "
                "VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(user_key, session, event_id, kind) DO UPDATE SET "
                "ts=excluded.ts, text=excluded.text, date=excluded.date",
                (_key(user), _sess(session), eid[:120], ts_v, kind, line[:500], str(date or "")[:40]),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def load_lines(db, user, session, event_ids):
    """Lines whose event id is in the frozen or named set. Empty when none match."""
    ids = _id_list(event_ids)[:200]
    if not db or not ids:
        return []
    try:
        c = _db(db)
        try:
            marks = ",".join("?" * len(ids))
            found = c.execute(
                "SELECT event_id, ts, kind, text, date FROM tp_draft_line "
                "WHERE user_key=? AND session=? AND event_id IN (%s) ORDER BY ts, event_id" % marks,
                [_key(user), _sess(session)] + ids,
            ).fetchall()
        finally:
            c.close()
    except Exception:
        return []
    out = []
    for eid, ts, kind, text, date in found:
        out.append({
            "text": text or "",
            "ts": ts,
            "session": _sess(session),
            "date": date or "",
            "event_id": eid,
            "kind": kind or "draft",
        })
    return out


def _recap_items(recap):
    if not recap:
        return []
    items = recap
    if isinstance(recap, str):
        s = recap.strip()
        if not s:
            return []
        if s[0] in "[{":
            try:
                items = json.loads(s)
            except Exception:
                items = [{"answer": s}]
        else:
            items = [{"answer": s}]
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    return items


def _recap_rows(recap):
    rows = []
    for item in _recap_items(recap):
        if isinstance(item, str):
            text, eid, ts, date = item, "", None, ""
        elif isinstance(item, dict):
            text = item.get("answer") or item.get("text") or ""
            eid = item.get("ref") or item.get("event_id") or ""
            ts = item.get("ts")
            date = item.get("date") or ""
        else:
            continue
        line = _first_line(text)
        if not line:
            continue
        rows.append({
            "text": line,
            "ts": ts,
            "session": "",
            "date": str(date or ""),
            "event_id": str(eid or ""),
            "kind": "recap",
        })
    return rows


def note_turn_lines(db, user, session, ctx):
    """Remember this turn's draft_summary and recap first lines for a later draft."""
    if not db or not isinstance(ctx, dict):
        return
    if str(ctx.get("draft_summary") or "").strip():
        note_line(
            db, user, session, ctx.get("note_event_id"), "draft",
            ctx.get("draft_summary"), ts=ctx.get("ts"), date=ctx.get("date") or "",
        )
    for row in _recap_rows(ctx.get("recap")):
        note_line(
            db, user, session, row.get("event_id"), "recap", row["text"],
            ts=row.get("ts"), date=row.get("date") or "",
        )


def draft_ids(resp, ctx):
    ids = _id_list((ctx or {}).get("source_event_ids"))
    if ids:
        return ids
    due = resp.get("summary_due") if isinstance(resp, dict) else None
    if isinstance(due, dict):
        ids = _id_list(due.get("l1_source_event_ids"))
        if ids:
            return ids
    return _id_list((ctx or {}).get("frozen_ids"))


def _current_lines(ctx, session):
    out = []
    line = _first_line((ctx or {}).get("draft_summary") or "")
    if line:
        out.append({
            "text": line,
            "ts": (ctx or {}).get("ts"),
            "session": session or "",
            "date": str((ctx or {}).get("date") or ""),
            "event_id": str((ctx or {}).get("note_event_id") or ""),
            "kind": "draft",
            "_current_turn": True,
        })
    for row in _recap_rows((ctx or {}).get("recap")):
        row["session"] = row.get("session") or session or ""
        row["_current_turn"] = True
        out.append(row)
    return out


def rows_for_draft(resp, ctx, db, user, session, scope=None):
    """Stored lines for the frozen ids, else this turn's draft_summary and recap.

    ctx draft_rows still win when nothing is stored, so older tests keep their draft.
    The current draft_summary is not added twice when its event id was just stored.
    """
    ctx = ctx or {}
    if scope is None:
        scope = _chain_scope_info(user, "", ctx)
    sess = _scoped_sess(session, _chain_id_of(ctx), scope)
    note_turn_lines(db, user, sess, ctx)
    rows = _filter_rows_for_scope(list(ctx.get("draft_rows") or []), scope)
    ids = _filter_ids_for_scope(draft_ids(resp, ctx), scope)
    stored = _filter_rows_for_scope(load_lines(db, user, sess, ids), scope) if db and ids else []
    if stored:
        seen = {_row_text(r) for r in stored}
        extra = [r for r in rows if _row_text(r) and _row_text(r) not in seen]
        return stored + extra
    if rows:
        return rows
    return _current_lines(ctx, sess)


def _parse_action(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in _YES or low == "ok":
        return {"ok": True, "edit": ""}
    if low.startswith("edit:"):
        return {"ok": False, "edit": s.split(":", 1)[1].strip()}
    return {"bad": True}


def _db(path):
    c = sqlite3.connect(path, timeout=10)
    c.execute(
        "CREATE TABLE IF NOT EXISTS tp_duty_nag("
        "user_key TEXT, session TEXT, kind TEXT, ignored INT, last_shown INT, "
        "snooze_until INT, draft TEXT, auto INT, PRIMARY KEY(user_key, session, kind))"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS tp_draft_line("
        "user_key TEXT, session TEXT, event_id TEXT, ts REAL, kind TEXT, text TEXT, "
        "date TEXT, PRIMARY KEY(user_key, session, event_id, kind))"
    )
    return c


def _key(user):
    return (user or "")[:80]


def _load(db, user, session, kind):
    if not db:
        return {"ignored": 0, "last_shown": 0, "snooze_until": 0, "draft": "", "auto": 0}
    try:
        c = _db(db)
        try:
            row = c.execute(
                "SELECT ignored, last_shown, snooze_until, draft, auto FROM tp_duty_nag "
                "WHERE user_key=? AND session=? AND kind=?",
                (_key(user), (session or "s")[:80], kind),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return {"ignored": 0, "last_shown": 0, "snooze_until": 0, "draft": "", "auto": 0}
    if not row:
        return {"ignored": 0, "last_shown": 0, "snooze_until": 0, "draft": "", "auto": 0}
    return {
        "ignored": int(row[0] or 0),
        "last_shown": int(row[1] or 0),
        "snooze_until": int(row[2] or 0),
        "draft": row[3] or "",
        "auto": int(row[4] or 0),
    }


def _save(db, user, session, kind, row):
    if not db:
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "INSERT OR REPLACE INTO tp_duty_nag VALUES(?,?,?,?,?,?,?,?)",
                (
                    _key(user),
                    (session or "s")[:80],
                    kind,
                    int(row.get("ignored") or 0),
                    int(row.get("last_shown") or 0),
                    int(row.get("snooze_until") or 0),
                    row.get("draft") or "",
                    int(row.get("auto") or 0),
                ),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def load_draft(user, session, kind, db=""):
    path = db or os.environ.get("SKV_TURN_PACK_DB") or ""
    if not path:
        return ""
    return _load(path, user, session, kind).get("draft") or ""


def resolve_summaries(l1_summary="", l2_summary="", l1_ok=False, l1_edit="", l2_ok=False, l2_edit="",
                      l1_action="", l2_action="", user="", session="", db=""):
    """Turn fields to the summary text remember should store. A miss is an error, not silence."""
    out = {
        "l1_summary": str(l1_summary or "").strip(),
        "l2_summary": str(l2_summary or "").strip(),
        "l1_error": None,
        "l2_error": None,
    }
    act1 = _parse_action(l1_action)
    edit1 = str(l1_edit or "").strip()
    ok1 = _yes(l1_ok)
    if act1 and act1.get("bad"):
        out["l1_error"] = {"error": "l1_action was not ok or edit", "accepted_form": L1_FORM}
    elif act1 and act1.get("edit"):
        edit1 = act1["edit"]
    elif act1 and act1.get("ok"):
        ok1 = True
    if edit1:
        out["l1_summary"] = edit1
    elif ok1 and not out["l1_summary"]:
        out["l1_error"] = {"error": "send your own text in l1_summary or l1_edit. l1_ok does not accept a server draft", "accepted_form": L1_FORM}
    act2 = _parse_action(l2_action)
    edit2 = str(l2_edit or "").strip()
    ok2 = _yes(l2_ok)
    if act2 and act2.get("bad"):
        out["l2_error"] = {"error": "l2_action was not ok or edit", "accepted_form": L2_FORM}
    elif act2 and act2.get("edit"):
        edit2 = act2["edit"]
    elif act2 and act2.get("ok"):
        ok2 = True
    if edit2:
        out["l2_summary"] = edit2
    elif ok2 and not out["l2_summary"]:
        out["l2_error"] = {"error": "send your own text in l2_edit or l2_summary. l2_ok does not accept a server draft", "accepted_form": L2_FORM}
    return out


def _blob(duty):
    if isinstance(duty, str):
        return duty
    if isinstance(duty, dict):
        return " ".join(str(duty.get(k) or "") for k in ("id", "kind", "do", "close", "note", "text"))
    return ""


def _is_l1(duty):
    if isinstance(duty, dict) and str(duty.get("id") or "").strip().lower() in ("duty_rules", "duties_more"):
        return False
    b = _blob(duty).lower().strip()
    if b.startswith(("rule ", "duty_rules_unchanged", "{'id': 'duty_rules'", '{"id": "duty_rules"')):
        return False
    if "l2" in b and "l1" not in b:
        return False
    return "l1" in b or "summary_due" in b or (isinstance(duty, dict) and duty.get("id") == "l1_overdue")


def nag_counts(db, user, session, chain_id=""):
    """Current ignored-turn counts for L1 and L2 in tp_duty_nag."""
    if not db:
        return {}
    scope = _chain_scope_info(user, chain_id) if chain_id else None
    sess = _scoped_sess(session, chain_id, scope)
    out = {}
    for kind in ("l1", "l2"):
        row = _load(db, user, sess, kind)
        n = int(row.get("ignored") or 0)
        if n > 0:
            out[kind] = n
    return out


def _rank(duty):
    if isinstance(duty, dict):
        did = str(duty.get("id") or "").strip().lower()
        if did == "profile_fact":
            return 72
        if str(duty.get("source") or "").strip().lower() == "rate":
            return 50
    b = _blob(duty).lower().strip()
    if b.startswith("overdue duty sensitive"):
        return 110
    if "l1" in b or (isinstance(duty, dict) and duty.get("id") == "l1_overdue"):
        return 100
    if "l2" in b:
        return 90
    if "profile" in b:
        return 80
    if "unsealed" in b:
        return 75
    if "missed_turns" in b or b.startswith("missed:"):
        return 70
    if b.startswith("overdue duty critical"):
        return 65
    if "cube" in b and "cube_vote" not in b:
        return 60
    if "vote" in b:
        return 50
    if "missed" in b:
        return 70
    if "search_as_missing" in b:
        return 35
    if "draft_summary_missing" in b:
        return 30
    return 10


def _one_line(duty):
    b = _blob(duty).lower()
    if "l1" in b or (isinstance(duty, dict) and duty.get("id") == "l1_overdue"):
        return "L1: close with " + L1_FORM
    if "l2" in b:
        return "L2: close with " + L2_FORM
    if "unsealed" in b:
        return "Unsealed: send recap, or duty=unsealed_gap_nothing."
    if "profile" in b:
        if isinstance(duty, dict):
            existing = " ".join(str(duty.get("do") or "").split())
            if existing and ("prof:p_" in existing or "duty_id" in existing or '"op"' in existing or "op:" in existing):
                return existing[:420]
        return "Profile: confirm, dismiss, or retract this duty. " + STATUS_FORM + "."
    if "cube" in b:
        return "Cube: publish or duty=cube_nothing. " + STATUS_FORM + "."
    if "vote" in b:
        return "Vote: cube_vote or duty=vote_nothing. " + STATUS_FORM + "."
    text = _blob(duty)
    text = " ".join(text.split())
    if len(text) > 180:
        text = text[:180].rstrip()
    return (text + " " + STATUS_FORM).strip()


def present_one(duties):
    """duty_rules stays. At most one other pending duty, as one line. The rest is a count."""
    rules, pending = [], []
    for d in duties or []:
        if isinstance(d, dict) and d.get("id") == "duty_rules":
            rules.append(d)
        elif isinstance(d, dict) and d.get("id") == "duties_more":
            continue
        elif isinstance(d, dict) and not str(d.get("do") or d.get("text") or d.get("close") or "").strip():
            continue
        elif isinstance(d, str) and "cube nudge:" in d.lower():
            continue
        else:
            pending.append(d)
    if len(pending) <= 1:
        return rules + pending
    best = max(pending, key=_rank)
    line = _one_line(best)
    if isinstance(best, dict):
        shown = dict(best)
        shown["close"] = line
        shown["do"] = line
    else:
        shown = line
    return rules + [shown, {"id": "duties_more", "do": "+%d more" % (len(pending) - 1)}]


def _l2_only(duty):
    b = _blob(duty).lower()
    return "l2" in b and "l1" not in b


def _l2_due(resp):
    due = resp.get("summary_due") if isinstance(resp, dict) else None
    if isinstance(due, dict) and due.get("l2"):
        return True
    for d in (resp.get("duties") or []) if isinstance(resp, dict) else []:
        if _l2_only(d):
            return True
    return False


def _l1_due(resp):
    due = resp.get("summary_due") if isinstance(resp, dict) else None
    if isinstance(due, dict) and (due.get("l1") or due.get("l1_pending")):
        pkg = due.get("l1_package") if isinstance(due.get("l1_package"), dict) else None
        if pkg is not None and not [x for x in (pkg.get("source_event_ids") or []) if str(x or "").strip()]:
            return False
        if "l1_source_event_ids" in due:
            raw_ids = due.get("l1_source_event_ids")
            if isinstance(raw_ids, (list, tuple)):
                has_ids = any(str(x or "").strip() for x in raw_ids)
            else:
                has_ids = bool(str(raw_ids or "").strip())
            if not has_ids and not (pkg and pkg.get("source_event_ids")):
                return False
        return True
    for d in (resp.get("duties") or []) if isinstance(resp, dict) else []:
        if _is_l1(d):
            if isinstance(d, dict) and "source_event_ids" in d:
                raw_ids = d.get("source_event_ids")
                if isinstance(raw_ids, (list, tuple)):
                    has_ids = any(str(x or "").strip() for x in raw_ids)
                else:
                    has_ids = bool(str(raw_ids or "").strip())
                if not has_ids:
                    continue
            return True
    return False


def _clear_l1(resp, auto=False):
    duties = [d for d in (resp.get("duties") or []) if not _is_l1(d)]
    resp["duties"] = duties
    due = resp.get("summary_due")
    if not isinstance(due, dict):
        return
    due = dict(due)
    due.pop("l1", None)
    due.pop("l1_pending", None)
    due.pop("l1_source_event_ids", None)
    due.pop("l1_package", None)
    due.pop("l1_auto", None)
    if due.get("l2") or due.get("l2_package"):
        resp["summary_due"] = due
    else:
        resp.pop("summary_due", None)


def _cover(resp, ctx, user, session, summary_text):
    conn = ctx.get("meta_conn")
    if conn is None or not str(summary_text or "").strip():
        return False
    try:
        from app.turn_pack import apply_l1_cover, l1_cover_rowids
        frozen = ctx.get("frozen_ids")
        if frozen is None:
            frozen = []
        rows = l1_cover_rowids(conn, ctx.get("source_event_ids") or [], user, frozen)
        head = ctx.get("head_rowid")
        decision = apply_l1_cover(conn, summary_text, rows, [], session or "s", head=head)
        try:
            conn.commit()
        except Exception:
            pass
        return bool(decision.get("ok"))
    except Exception:
        return False


def _parse_status(raw, kind):
    status = str(raw or "").strip()
    if not status or status.upper() == "KEEP":
        return {"action": "keep"}
    if status.upper() == "DONE":
        if kind in ("l1", "l2"):
            form = L1_FORM if kind == "l1" else L2_FORM
            return {"action": "reject", "error": "DONE does not close %s" % kind.upper(), "accepted_form": form}
        return {"action": "done"}
    m = _SNOOZE.match(status.upper())
    if m:
        n = int(m.group(1))
        if 1 <= n <= 50:
            return {"action": "snooze", "n": n}
        return {"action": "reject", "error": "SNOOZE n must be 1..50", "accepted_form": STATUS_FORM}
    return {"action": "reject", "error": "unknown duty status", "accepted_form": STATUS_FORM}


def _texts(resp, ctx, scope=None):
    rows = list(ctx.get("draft_texts") or [])
    if rows:
        return _filter_texts_for_scope(rows, scope, from_facts=False)
    out = []
    for f in (resp.get("facts") or []):
        out.append(f)
    return _filter_texts_for_scope(out, scope, from_facts=True)


def _pending_n(resp):
    due = resp.get("summary_due") if isinstance(resp, dict) else None
    if isinstance(due, dict):
        try:
            return int(due.get("l1_pending") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _offer_profile(resp, ctx):
    if ctx.get("_profile_closed"):
        return
    offer = profile_fact_offer(ctx.get("message") or "")
    if not offer:
        return
    duties = list(resp.get("duties") or [])
    if any(isinstance(d, dict) and d.get("id") == "profile_fact" for d in duties):
        return
    duties.append(offer)
    resp["duties"] = duties


def _take_profile(resp, ctx):
    """Accept profile_fact yes, no, or text. Does not write a profile row."""
    if not isinstance(ctx, dict) or "profile_fact" not in ctx:
        return
    raw = ctx.get("profile_fact")
    if raw is None or str(raw).strip() == "":
        return
    if "\n" in str(raw):
        resp["profile_fact_error"] = {"error": "profile_fact must be one line", "accepted_form": PROFILE_FORM}
        return
    text = " ".join(str(raw).split())
    low = text.lower()
    if low in ("yes", "no") or len(text) >= 8:
        resp["profile_fact_result"] = low if low in ("yes", "no") else "text"
        ctx["_profile_closed"] = True
        resp["duties"] = [
            d for d in (resp.get("duties") or [])
            if not (isinstance(d, dict) and d.get("id") == "profile_fact")
        ]
        return
    resp["profile_fact_error"] = {
        "error": "profile_fact was not yes, no, or text",
        "accepted_form": PROFILE_FORM,
    }


def _clear_l2(resp, auto=False):
    resp["duties"] = [d for d in (resp.get("duties") or []) if not _l2_only(d)]
    due = resp.get("summary_due")
    if not isinstance(due, dict):
        return
    due = dict(due)
    due.pop("l2", None)
    due.pop("l2_pending", None)
    due.pop("l2_source_l1_ids", None)
    due.pop("l2_package", None)
    due.pop("l2_auto", None)
    if any(due.get(k) for k in ("l1", "l1_pending", "l1_package")):
        resp["summary_due"] = due
    else:
        resp.pop("summary_due", None)


def _pending_n2(resp):
    due = resp.get("summary_due") if isinstance(resp, dict) else None
    if not isinstance(due, dict):
        return 0
    for key in ("l2_pending", "l1_pending"):
        try:
            n = int(due.get(key) or 0)
        except (TypeError, ValueError):
            n = 0
        if n:
            return n
    return 0


def _present(resp, ctx):
    _offer_profile(resp, ctx)
    resp["duties"] = present_one(resp.get("duties") or [])
    return resp


def _quiet_l2(resp, ctx, db, user, session, rows, scope=None):
    """Store an L2 draft while L1 is the line on screen. Do not count an ignore."""
    if not _l2_due(resp) or resp.get("l2_closed"):
        return
    sess = _scoped_sess(session, _chain_id_of(ctx), scope)
    row = _load(db, user, sess, "l2")
    if row.get("draft"):
        return
    draft = draft_text(_texts(resp, ctx, scope=scope), 2, rows=rows, raw_chars=ctx.get("raw_chars"))
    if not draft:
        return
    row["draft"] = draft
    _save(db, user, sess, "l2", row)
    resp["l2_draft"] = draft


def _nag_l2(resp, ctx, db, user, session, turn_no, cooldown, limit, rows=None, scope=None):
    """Shown only when L1 is not the pending line. The server does not write the draft."""
    sess = _scoped_sess(session, _chain_id_of(ctx), scope)
    row = _load(db, user, sess, "l2")
    if row.get("auto"):
        # T139: clear stale legacy l2_auto flag instead of suppressing L2 duties
        row["auto"] = 0
        _save(db, user, sess, "l2", row)
    resp.pop("l2_auto", None)
    if row.get("snooze_until") and turn_no < int(row["snooze_until"]):
        _clear_l2(resp, auto=False)
        return _present(resp, ctx)
    if rows is None:
        rows = rows_for_draft(resp, ctx, db, user, session, scope=scope)
    draft = draft_text(_texts(resp, ctx, scope=scope), 2, rows=rows, raw_chars=ctx.get("raw_chars"))
    if draft:
        row["draft"] = draft
        resp["l2_draft"] = draft
    else:
        resp.pop("l2_draft", None)
    row["ignored"] = int(row.get("ignored") or 0) + 1
    # duty_now is the close. A fifth miss stays friction, not a server draft.
    show = row["ignored"] <= 3 or (turn_no - int(row.get("last_shown") or 0)) >= cooldown
    row["last_shown"] = turn_no if show else row.get("last_shown") or 0
    _save(db, user, sess, "l2", row)
    if show:
        _apply_l2_friction(resp, l2_friction_line(row["ignored"], _pending_n2(resp)))
        _seal_mark(resp, int(row["ignored"]) >= 3)
    else:
        _clear_l2(resp, auto=False)
        _seal_mark(resp, False)
    return _present(resp, ctx)


def settle(resp, ctx, db, user, session, turn_no):
    """Draft, close, snooze, then one pending line. Never raises. The server does not auto-write a summary."""
    if not isinstance(resp, dict):
        return resp
    try:
        out = _settle(resp, ctx or {}, db, user, session, int(turn_no or 0))
    except Exception:
        return resp
    try:   # an L2 closed here by the agent's own text must reset the duty_rules counters too
        if isinstance(out, dict) and out.get("l2_closed") and user:
            from app import duty_rules
            duty_rules.note_closed(user, session, "l2")
    except Exception:
        pass
    return out


def _settle(resp, ctx, db, user, session, turn_no):
    limit = int(ctx.get("nag_limit") or IGNORE_LIMIT)
    cooldown = int(ctx.get("cooldown_k") or COOLDOWN_K)
    scope = _chain_scope_info(user, "", ctx)
    sess = _scoped_sess(session, _chain_id_of(ctx), scope)
    if ctx.get("l1_reject"):
        resp["l1_error"] = ctx["l1_reject"]
    if ctx.get("l2_reject"):
        resp["l2_error"] = ctx["l2_reject"]
    _take_profile(resp, ctx)
    row = _load(db, user, sess, "l1")
    if row.get("auto"):
        # T139: clear stale legacy l1_auto flag instead of suppressing L1 duties
        row["auto"] = 0
        _save(db, user, sess, "l1", row)
    resp.pop("l1_auto", None)
    summary = str(ctx.get("l1_summary") or "").strip()
    edit = str(ctx.get("l1_edit") or "").strip()
    via_ok = _yes(ctx.get("l1_ok"))
    act = _parse_action(ctx.get("l1_action"))
    if act and act.get("bad") and not resp.get("l1_error"):
        resp["l1_error"] = {"error": "l1_action was not ok or edit", "accepted_form": L1_FORM}
    elif act and act.get("edit"):
        edit = act["edit"]
    elif act and act.get("ok"):
        via_ok = True
    accepted = False
    if edit:
        summary = edit
        via_ok = False
    if via_ok and not summary and not edit:
        resp["l1_error"] = {"error": "send your own text in l1_summary or l1_edit. l1_ok does not accept a server draft", "accepted_form": L1_FORM}
        via_ok = False
    # finish() feeds l1_summary into the summary check on the same turn.
    # That text is not a close here. duty_now accepts it after the check.
    # A close inside settle is l1_edit, or l1_ok together with the agent's text.
    if not via_ok and not edit:
        summary = ""
    if summary and not via_ok and len(summary) < 40 and not resp.get("l1_error"):
        resp["l1_error"] = {"error": "l1 text is shorter than 40 characters", "accepted_form": L1_FORM}
        summary = ""
    l2_summary = str(ctx.get("l2_summary") or "").strip()
    l2_edit = str(ctx.get("l2_edit") or "").strip()
    l2_ok = _yes(ctx.get("l2_ok"))
    act2 = _parse_action(ctx.get("l2_action"))
    if act2 and act2.get("bad") and not resp.get("l2_error"):
        resp["l2_error"] = {"error": "l2_action was not ok or edit", "accepted_form": L2_FORM}
    elif act2 and act2.get("edit"):
        l2_edit = act2["edit"]
    elif act2 and act2.get("ok"):
        l2_ok = True
    if l2_edit:
        l2_summary = l2_edit
        l2_ok = False
    if l2_ok and not l2_summary and not l2_edit:
        resp["l2_error"] = {"error": "send your own text in l2_edit or l2_summary. l2_ok does not accept a server draft", "accepted_form": L2_FORM}
        l2_ok = False
    # Same split as L1: the check text is not a settle close.
    if not l2_ok and not l2_edit:
        l2_summary = ""
    if l2_summary and not l2_ok and len(l2_summary) < 40 and not resp.get("l2_error"):
        resp["l2_error"] = {"error": "l2 text is shorter than 40 characters", "accepted_form": L2_FORM}
        l2_summary = ""
    if l2_summary and not (resp.get("l2_error") and not l2_ok):
        resp["l2_closed"] = True
        if l2_ok:
            resp.pop("l2_error", None)
        _clear_l2(resp, auto=False)
        row2 = _load(db, user, sess, "l2")
        row2["ignored"] = 0
        row2["auto"] = 0
        _save(db, user, sess, "l2", row2)
    kind = "l1" if (_l1_due(resp) or summary) else ("l2" if _l2_due(resp) else "other")
    status = _parse_status(ctx.get("duty_status"), kind)
    if status["action"] == "reject":
        resp["duty_error"] = {"error": status["error"], "accepted_form": status["accepted_form"]}
    if summary and not (resp.get("l1_error") and not via_ok):
        ok = _cover(resp, ctx, user, session, summary) if ctx.get("meta_conn") is not None else True
        if ok:
            accepted = True
            resp["l1_closed"] = True
            if via_ok:
                resp.pop("l1_error", None)
            _clear_l1(resp, auto=False)
            row["ignored"] = 0
            row["auto"] = 0
            _save(db, user, sess, "l1", row)
        elif ctx.get("meta_conn") is not None:
            resp["l1_error"] = {
                "error": "l1_summary was not tied to a stored event",
                "accepted_form": L1_FORM,
            }
    if status["action"] == "snooze" and not accepted:
        if kind == "l2":
            row2 = _load(db, user, sess, "l2")
            row2["snooze_until"] = turn_no + status["n"]
            _save(db, user, sess, "l2", row2)
            _clear_l2(resp, auto=False)
            resp["l2_snoozed"] = status["n"]
            return _present(resp, ctx)
        row["snooze_until"] = turn_no + status["n"]
        _save(db, user, sess, "l1", row)
        _clear_l1(resp, auto=False)
        resp["l1_snoozed"] = status["n"]
        return _present(resp, ctx)
    if status["action"] == "done" and not _l1_due(resp):
        resp["duty_closed"] = "DONE"
    if accepted:
        built = resp.get("summary_build")
        if isinstance(built, dict) and not built.get("ok") and resp.get("next_step") == built.get("ready_call"):
            resp["next_step"] = "L1 accepted."
        _seal_mark(resp, False)
        return _present(resp, ctx)
    # T147: When /remember accepted l1_summary on this turn, reset tp_duty_nag for this chain
    # and clear [L1 ✗] so subsequent turns start fresh instead of carrying over stale miss counts.
    _built_chk = resp.get("summary_build") if isinstance(resp.get("summary_build"), dict) else None
    _l1_saved_ok = bool(
        ctx.get("l1_just_saved")
        and not resp.get("l1_error")
        and not (_built_chk is not None and not _built_chk.get("ok"))
    )
    if _l1_saved_ok:
        if row.get("ignored") or row.get("auto") or row.get("last_shown"):
            row["ignored"] = 0
            row["auto"] = 0
            row["last_shown"] = 0
            _save(db, user, sess, "l1", row)
        _seal_mark(resp, False)
        if not _l1_due(resp):
            resp["l1_closed"] = True
            return _present(resp, ctx)
    if not _l1_due(resp):
        if _l2_due(resp) and not resp.get("l2_closed"):
            return _nag_l2(resp, ctx, db, user, session, turn_no, cooldown, limit, scope=scope)
        return _present(resp, ctx)
    if row.get("snooze_until") and turn_no < int(row["snooze_until"]):
        _clear_l1(resp, auto=False)
        return _present(resp, ctx)
    texts = _texts(resp, ctx, scope=scope)
    rows = rows_for_draft(resp, ctx, db, user, session, scope=scope)
    _quiet_l2(resp, ctx, db, user, session, rows, scope=scope)
    draft = draft_text(texts, 1, rows=rows, raw_chars=ctx.get("raw_chars"))
    if draft:
        row["draft"] = draft
        resp["l1_draft"] = draft
    else:
        resp.pop("l1_draft", None)
    row["ignored"] = int(row.get("ignored") or 0) + 1
    # Friction is visible on turns 1..3. Later repeats wait for the cooldown.
    # The fifth miss does not write an extractive draft. duty_now asks for the agent's text.
    show = row["ignored"] <= 3 or (turn_no - int(row.get("last_shown") or 0)) >= cooldown
    row["last_shown"] = turn_no if show else row.get("last_shown") or 0
    _save(db, user, sess, "l1", row)
    if show:
        _apply_friction(resp, friction_line(row["ignored"], _pending_n(resp)))
        _seal_mark(resp, int(row["ignored"]) >= 3)
    else:
        _clear_l1(resp, auto=False)
        _seal_mark(resp, False)
    return _present(resp, ctx)


def replay_close_rate():
    """Fixture replay of four agents. Not a live log and not an event id."""
    import tempfile
    before = _replay(close=False, limit=10 ** 6)
    after = _replay(close=True, limit=IGNORE_LIMIT)
    return {"before": before, "after": after, "n": 4, "source": "duty_close.replay_close_rate fixture"}


def _replay(close, limit):
    import tempfile
    closed = 0
    for i in range(4):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            did = False
            for turn in range(1, 6):
                resp = {
                    "verdict": "pass",
                    "facts": [{"fact": "The desk note and the board item were both checked."}],
                    "summary_due": {"l1": "due", "l1_pending": 20, "l1_source_event_ids": "e1"},
                    "duties": [],
                }
                ctx = {"nag_limit": limit, "cooldown_k": 1, "draft_texts": ["The desk note was checked."]}
                if close and i < 3 and turn == 2:
                    ctx["l1_edit"] = "Stage 1: the desk note was checked and the board item was closed."
                settle(resp, ctx, path, "agent%d" % i, "s", turn)
                if resp.get("l1_closed") or resp.get("l1_auto"):
                    did = True
                    break
            if did:
                closed += 1
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    return closed / 4.0
