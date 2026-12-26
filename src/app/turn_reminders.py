"""Deferred turn reminders: silent until due, then a compact protected list."""
from __future__ import annotations

import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
_TZ_RE = r"(?:MSK|МСК|UTC|Z|[+-]\d{2}:?\d{2})"
_TIME_OPT_RE = r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*" + _TZ_RE + r")?)?"
_ISO_TIME_OPT_RE = r"(?:(?:\s+|T)\d{1,2}:\d{2}(?::\d{2})?(?:\s*" + _TZ_RE + r")?)?"
_DONE = re.compile(r"^remind\s+done\s+([A-Za-z0-9_.-]{2,40})\s*$", re.I)
_HEAD = re.compile(
    r"^remind\s+(?P<when>\+?\d+\s*t|\+?\d+\s*turns?|in_turns:\s*\d+|"
    r"(?:today|tomorrow|day[_-]after[_-]tomorrow)" + _TIME_OPT_RE + r"|"
    r"\d{4}-\d{2}-\d{2}" + _ISO_TIME_OPT_RE + r")\s*:\s*(?P<body>.+)$",
    re.I,
)
_REL_RE = re.compile(
    r"^(today|tomorrow|day[_-]after[_-]tomorrow)"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(" + _TZ_RE + r"))?)?$",
    re.I,
)
_ABS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})"
    r"(?:(?:\s+|T)(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(" + _TZ_RE + r"))?)?$",
    re.I,
)


def _now(now=None):
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=MSK)
        return now.timestamp()
    return float(now)


def _conn(uid):
    from app import shelves as _sh
    c = _sh.connect(uid)
    c.execute(
        "CREATE TABLE IF NOT EXISTS turn_reminders ("
        "id TEXT PRIMARY KEY, session TEXT, due_turn INTEGER, due_at REAL, "
        "do TEXT, why TEXT, close TEXT, status TEXT, created_at TEXT, shown_count INTEGER DEFAULT 0)"
    )
    cols = {r[1] for r in c.execute("PRAGMA table_info(turn_reminders)")}
    if "shown_count" not in cols:
        c.execute("ALTER TABLE turn_reminders ADD COLUMN shown_count INTEGER DEFAULT 0")
    return c


def parse_remind(note, reminder_status=""):
    """Return ('set', spec) | ('done', [ids]) | ('noop', None)."""
    done_ids = []
    raw = (note or "").strip()
    m = _DONE.match(raw)
    if m:
        done_ids.append(m.group(1))
    rows = None
    if isinstance(reminder_status, list):
        rows = reminder_status
    elif isinstance(reminder_status, str) and reminder_status.strip().startswith("["):
        try:
            import json
            rows = json.loads(reminder_status)
        except Exception:
            rows = None
    for row in rows or []:
        if isinstance(row, dict) and str(row.get("s") or row.get("status") or "").upper() == "DONE" and row.get("id"):
            rid = str(row["id"]).strip()
            if rid and rid not in done_ids:
                done_ids.append(rid)
    if done_ids:
        return "done", done_ids
    h = _HEAD.match(raw)
    if not h:
        return "noop", None
    when = h.group("when").strip()
    parts = [p.strip() for p in h.group("body").split("|")]
    spec = {"do": parts[0] if parts else "", "why": parts[1] if len(parts) > 1 else "", "close": parts[2] if len(parts) > 2 else ""}
    low = when.lower().replace(" ", "")
    if re.match(r"^\+?\d+t(?:urns?)?$", low) or low.startswith("in_turns:"):
        n = int(re.search(r"\d+", when).group(0))
        spec["in_turns"] = max(1, n)
    else:
        spec["at"] = when
    if len(spec["do"]) < 3:
        return "noop", None
    return "set", spec


def _parse_tz(raw):
    s = (raw or "").strip().lower()
    if not s or s in ("msk", "мск"):
        return MSK
    if s in ("utc", "z"):
        return timezone.utc
    m = re.match(r"^([+-])(\d{2}):?(\d{2})$", s)
    if not m:
        return None
    h, mn = int(m.group(2)), int(m.group(3))
    if h > 23 or mn > 59:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return timezone(timedelta(hours=sign * h, minutes=sign * mn))


def _due_at(when, now_ts):
    raw = (when or "").strip()
    mr = _REL_RE.match(raw)
    if mr:
        word = mr.group(1).lower().replace("-", "_")
        days = {"today": 0, "tomorrow": 1, "day_after_tomorrow": 2}[word]
        hour = int(mr.group(2)) if mr.group(2) is not None else 9
        minute = int(mr.group(3)) if mr.group(3) is not None else 0
        second = int(mr.group(4)) if mr.group(4) is not None else 0
        tz = _parse_tz(mr.group(5))
        if tz is None or hour > 23 or minute > 59 or second > 59:
            return None
        base = datetime.fromtimestamp(now_ts, tz)
        d = (base + timedelta(days=days)).replace(hour=hour, minute=minute, second=second, microsecond=0)
        return d.timestamp()
    m = _ABS_RE.match(raw)
    if not m:
        return None
    hour = int(m.group(2)) if m.group(2) is not None else 9
    minute = int(m.group(3)) if m.group(3) is not None else 0
    second = int(m.group(4)) if m.group(4) is not None else 0
    tz = _parse_tz(m.group(5))
    if tz is None or hour > 23 or minute > 59 or second > 59:
        return None
    try:
        d = datetime.strptime(m.group(1), "%Y-%m-%d").replace(
            hour=hour, minute=minute, second=second, microsecond=0, tzinfo=tz
        )
    except ValueError:
        return None
    return d.timestamp()


def add(uid, session, spec, turn_n=0, now=None):
    now_ts = _now(now)
    due_turn, due_at = None, None
    if spec.get("in_turns"):
        due_turn = int(turn_n) + int(spec["in_turns"])
    else:
        due_at = _due_at(spec.get("at") or "", now_ts)
        if due_at is None or due_at < now_ts - 60:
            raise ValueError("unknown or past remind time")
    sess = session or "s"
    do_txt = (spec.get("do") or "").strip()
    c = _conn(uid)
    try:
        if due_turn is not None:
            ex = c.execute(
                "SELECT id FROM turn_reminders WHERE session=? AND status='open' AND do=? AND coalesce(due_turn,-1)=?",
                (sess, do_txt, int(due_turn)),
            ).fetchone()
        else:
            ex = c.execute(
                "SELECT id FROM turn_reminders WHERE session=? AND status='open' AND do=? AND due_turn IS NULL AND abs(coalesce(due_at,0)-?)<1",
                (sess, do_txt, float(due_at)),
            ).fetchone()
        if ex:
            return ex[0]
        rid = "r_" + uuid.uuid4().hex[:8]
        c.execute(
            "INSERT INTO turn_reminders (id, session, due_turn, due_at, do, why, close, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,'open',?)",
            (rid, sess, due_turn, due_at, do_txt, spec.get("why") or "",
             spec.get("close") or "", datetime.fromtimestamp(now_ts, MSK).strftime("%Y-%m-%d %H:%M")),
        )
        c.commit()
    finally:
        c.close()
    return rid


def done(uid, rid):
    c = _conn(uid)
    try:
        c.execute("UPDATE turn_reminders SET status='done' WHERE id=? AND status='open'", (rid,))
        n = c.total_changes
        c.commit()
    finally:
        c.close()
    return n > 0


def _focus_line(rid, text, n):
    return 'FOCUS: [missed %dx] %s — close with note="remind done %s"' % (int(n), text or "", rid)


def due(uid, session, turn_n=0, now=None):
    now_ts = _now(now)
    c = _conn(uid)
    try:
        rows = c.execute(
            "SELECT id, do, why, close, coalesce(shown_count,0) FROM turn_reminders WHERE session=? AND status='open' AND ("
            "(due_turn IS NOT NULL AND due_turn<=?) OR (due_at IS NOT NULL AND due_at<=?))",
            (session or "s", int(turn_n), now_ts),
        ).fetchall()
        out = []
        for rid, do, why, close, shown in rows:
            n = int(shown or 0) + 1
            c.execute("UPDATE turn_reminders SET shown_count=? WHERE id=?", (n, rid))
            item = {
                "id": rid,
                "do": do or "",
                "why": why or "",
                "close": close or "",
                "how_to_close": "note='remind done %s'" % rid,
            }
            if n >= 3:
                item["focus"] = _focus_line(rid, do or "", n)
            out.append(item)
        if rows:
            c.commit()
    finally:
        c.close()
    return out


def apply(resp, uid, session, note="-", reminder_status="", turn_n=0, now=None):
    if not uid or not isinstance(resp, dict):
        return resp
    op, payload = parse_remind(note, reminder_status)
    if op == "done" and payload:
        for rid in (payload if isinstance(payload, list) else [payload]):
            done(uid, rid)
    elif op == "set" and payload:
        if resp.get("saved") is not False and resp.get("verdict") != "revise":
            try:
                add(uid, session, payload, turn_n=turn_n, now=now)
            except Exception:
                pass
    fired = due(uid, session, turn_n=turn_n, now=now)
    if fired:
        resp["reminders"] = fired
        focus = [x["focus"] for x in fired if x.get("focus")]
        if focus:
            resp["focus"] = focus
        elif "focus" in resp:
            resp.pop("focus", None)
    else:
        if "reminders" in resp:
            resp.pop("reminders", None)
        if "focus" in resp:
            resp.pop("focus", None)
    return resp
