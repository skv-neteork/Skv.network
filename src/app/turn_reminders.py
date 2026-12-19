"""Deferred turn reminders: silent until due, then a compact protected list."""
from __future__ import annotations

import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
_DONE = re.compile(r"^remind\s+done\s+([A-Za-z0-9_.-]{2,40})\s*$", re.I)
_HEAD = re.compile(
    r"^remind\s+(?P<when>\+?\d+\s*t|\+?\d+\s*turns?|in_turns:\s*\d+|tomorrow|day_after_tomorrow|"
    r"\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2})?)\s*:\s*(?P<body>.+)$",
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
        "do TEXT, why TEXT, close TEXT, status TEXT, created_at TEXT)"
    )
    return c


def parse_remind(note, reminder_status=""):
    """Return ('set', spec) | ('done', id) | ('noop', None)."""
    raw = (note or "").strip()
    m = _DONE.match(raw)
    if m:
        return "done", m.group(1)
    blob = reminder_status
    if isinstance(blob, str) and blob.strip().startswith("["):
        try:
            import json
            rows = json.loads(blob)
            for row in rows or []:
                if str((row or {}).get("s") or "").upper() == "DONE" and (row or {}).get("id"):
                    return "done", str(row["id"])
        except Exception:
            pass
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


def _due_at(when, now_ts):
    base = datetime.fromtimestamp(now_ts, MSK)
    low = (when or "").strip().lower()
    if low == "tomorrow":
        d = (base + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        return d.timestamp()
    if low in ("day_after_tomorrow", "day-after-tomorrow"):
        d = (base + timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
        return d.timestamp()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}):(\d{2}))?$", when.strip())
    if not m:
        return None
    hour = int(m.group(2) or 9)
    minute = int(m.group(3) or 0)
    d = datetime.strptime(m.group(1), "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=MSK)
    return d.timestamp()


def add(uid, session, spec, turn_n=0, now=None):
    now_ts = _now(now)
    rid = "r_" + uuid.uuid4().hex[:8]
    due_turn, due_at = None, None
    if spec.get("in_turns"):
        due_turn = int(turn_n) + int(spec["in_turns"])
    else:
        due_at = _due_at(spec.get("at") or "", now_ts)
        if due_at is None:
            raise ValueError("unknown remind time")
    c = _conn(uid)
    try:
        c.execute(
            "INSERT INTO turn_reminders (id, session, due_turn, due_at, do, why, close, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,'open',?)",
            (rid, session or "s", due_turn, due_at, spec.get("do") or "", spec.get("why") or "",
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


def due(uid, session, turn_n=0, now=None):
    now_ts = _now(now)
    c = _conn(uid)
    try:
        rows = c.execute(
            "SELECT id, do, why, close FROM turn_reminders WHERE session=? AND status='open' AND ("
            "(due_turn IS NOT NULL AND due_turn<=?) OR (due_at IS NOT NULL AND due_at<=?))",
            (session or "s", int(turn_n), now_ts),
        ).fetchall()
    finally:
        c.close()
    out = []
    for rid, do, why, close in rows:
        item = {
            "id": rid,
            "do": do or "",
            "why": why or "",
            "close": close or "",
            "how_to_close": "note='remind done %s'" % rid,
        }
        out.append(item)
    return out


def apply(resp, uid, session, note="-", reminder_status="", turn_n=0, now=None):
    if not uid or not isinstance(resp, dict):
        return resp
    op, payload = parse_remind(note, reminder_status)
    if op == "done" and payload:
        done(uid, payload)
    elif op == "set" and payload:
        try:
            add(uid, session, payload, turn_n=turn_n, now=now)
        except Exception:
            pass
    fired = due(uid, session, turn_n=turn_n, now=now)
    if fired:
        resp["reminders"] = fired
    elif "reminders" in resp:
        resp.pop("reminders", None)
    return resp
