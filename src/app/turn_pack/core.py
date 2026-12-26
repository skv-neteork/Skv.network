"""T84 turn pack: fact diet, date window, duty close-lines, desk, next_step.

Pure helpers plus a small sidecar (ids and hashes only). finish() never raises.
The live constitution and the live profile are not written here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    _MSK = ZoneInfo("Europe/Moscow")
except Exception:  # pragma: no cover
    _MSK = None

_DEFAULT_DB = "/data/skv/metadata_store/turn_pack.db"
_SESSION_TAIL = 50
_WINDOW_CAP = 5
_SEEN_CAP = 80
# Novelty: a fact shown on turn N is held back until turn N + _SEEN_TTL, then may return.
_SEEN_TTL = 18
_SEEN_KEEP = 240
# Soft topic filter for normal compact rows (GB-29).
SOFT_COS = 0.45      # mml12 cosine to the query or search_as that counts as on topic (calibrated 28.11: hit cos p10 0.49, min 0.41)
SOFT_FACTOR = 0.3    # score multiplier for a row that fails every topic test
SOFT_FILL = 3        # off-topic rows only fill up to this many facts

_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_URL = re.compile(r"https?://\S+|www\.\S+", re.I)
_GH = re.compile(r"github\.com/\S+", re.I)
_SURGE = re.compile(r"nssurge|surge\.sh", re.I)
_MASKED = re.compile(r"https?://\S*(?:\*{3,}|\[secret\]|sk-\*{2,})", re.I)
_REF = re.compile(r"\bt(\d{1,7})u\b", re.I)
_CORE = "AUTHOR CUBE CORE ("
_CUBE_ID = re.compile(r"cube_[0-9a-f]{8,}")
_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DMY = re.compile(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b")
_UNIT_AFTER = re.compile(
    r"(?i)^\s*(?:(?:кб|мб|гб|тб|kb|mb|gb|tb|kib|mib|gib|тыс|млн|байт|bytes?|руб|usd|eur|ms|мс|сек|мин|ram|vram|cpu|ядр\w*|ghz|mhz|ггц|мгц|раз)\b|[%₽$€×x](?!\w))")
# "~1.12", "≈1.5", "x1.5", "v1.12", "1.12.3": a size or version, not a date.
_NUM_BEFORE = re.compile(r"(?i)(?:[~≈×x]|\bv|\d[.,]|\+|-)\s*$")
_MON = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
_NAMED = re.compile(
    r"\b(\d{1,2})\s+([A-Za-zА-Яа-яё]{3,})\s+(20\d{2})\b",
    re.I,
)
_TIME_PHRASE = re.compile(
    r"(?i)\b("
    r"yesterday|today|tomorrow|day before yesterday|the day before|a week ago|last week|"
    r"вчера|сегодня|завтра|позавчера|неделю назад|на прошлой неделе"
    r")\b"
)
_BOILER = re.compile(r"(?i)^(ok|test|n/?a|none|todo|tbd|see above|as discussed|note)\.?$")

# One line each: when to use + a minimal example. Keep this aligned with B/C/I.
DESK_LINES = (
    "memory_search: search the event, not the question. Yesterday (MSK) is since=until=that day. memory_search(query=\"gift\", since=\"YYYY-MM-DD\", until=\"YYYY-MM-DD\"). If weak, pass deep=true (legacy: memory_recall_later).",
    "board: board_act(action=\"start\"|\"done\"|\"park\", item_id=\"...\"). A \"looks done, close?\" line is a choice, not a close.",
    "reminders: turn(note=\"remind tomorrow: <what>\") or turn(note=\"remind done <id>\").",
    "critical: turn(critical=\"lasting fact\"). A critical that belongs to an L1/L2 is a line inside that record: CRITICAL: title [ev:id].",
    "L1/L2: turn(l1_summary=\"stages\", source_event_ids=\"ev,ev\") and l2_summary with those source ids. Critical lines sit inside the record.",
    "cubes: cube(action=\"search\"|\"get\"|\"create\"|\"vote\"|\"install\") (legacy cube_* aliases work). Install only after a yes. Nothing new: duty=cube_nothing + reason.",
    "file_lock: file_lock(action=\"claim\"|\"check\"|\"release\", path=\"...\") for shared multi-agent file edits.",
    "profile: lasting rules via turn(profile=[{\"op\":\"add\",\"kind\":\"rule\",\"text\":\"...\"}]).",
    "vault: secrets only. turn(sensitive=\"exact\") or vault_inject. Never paste a secret into chat, cubes, or profile.",
    "drive: drive_list / drive_read / drive_put / drive_sync on this memory line.",
)


def _hash(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:12]


def _user_key(user):
    return hashlib.sha256((user or "").strip().lower().encode("utf-8", "replace")).hexdigest()[:16]


def tok(obj):
    """Same token estimate as turn_diet._tok: json length // 4, at least 1."""
    raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    return max(1, len(raw) // 4)










def _when_on():
    return (os.environ.get("SKV_WHEN") or "").strip().lower() in ("1", "on", "true", "yes")




def window_for_turn(message, when=None, today=None):
    """SKV_WHEN off keeps the word guess and ignores when. On uses resolve_window."""
    try:
        if _when_on():
            return resolve_window(message, when, today=today)
    except Exception:
        pass
    return date_window(message, today=today), ""


_WHEN_HINT = 'If the user refers to time, pass when={since,until} ISO dates, or when="-" when the words are only an example.'








def _fact_time(fact):
    return str((fact or {}).get("time") or "")






def _day_of(time_s):
    m = re.search(r"(20\d{2}-\d{2}-\d{2})", str(time_s or ""))
    return m.group(1) if m else ""


def _in_window(fact, window):
    """A full timestamp uses the MSK span of since/until. A date-only stamp stays on the calendar day."""
    if not window:
        return False
    ts = _fact_time(fact).strip()
    if not ts:
        return False
    since = str(window.get("since") or "")
    until = str(window.get("until") or "")
    if len(ts) <= 10:
        day = _day_of(ts)
        if not day:
            return False
        return (not since or since[:10] <= day) and (not until or day <= until[:10])
    try:
        from app.search_window import msk_bounds
        start = msk_bounds(since[:10])[0] if len(since) >= 10 else None
        end = msk_bounds(until[:10])[1] if len(until) >= 10 else None
    except Exception:
        start = end = None
    stamp = ts[:16]
    if start or end:
        if start and stamp < start:
            return False
        if end and stamp >= end:
            return False
        return True
    day = _day_of(ts)
    if not day:
        return False
    return (not since or since[:10] <= day) and (not until or day <= until[:10])




def _signal_on():
    return (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in ("1", "on", "true", "yes")




def _signal_removed(before, after, reason, on):
    if not on:
        return
    try:
        from app.signal_log import note_removed
        note_removed(before, after, reason)
    except Exception:
        return










def nest_critical(records, criticals, rows=None):
    """Put critical marks inside L1/L2 via memory_pack888._attach_critical.

    Returns (records, placed short ev ids). When rows do not map, a critical is
    attached only if the L1/L2 text cites its ev. The line format is the helper's.
    """
    from app.memory_pack888 import _attach_critical
    rows = dict(rows or {})
    cited = not rows
    n = 1
    for name in ("l2", "l1", "raw"):
        block = records.setdefault(name, {"included": []})
        for rec in block.get("included") or []:
            if "row_lo" not in rec or "row_hi" not in rec:
                rec["row_lo"] = rec["row_hi"] = n
            n += 1
            if not cited:
                continue
            text = "%s %s" % (rec.get("body") or "", rec.get("text") or "")
            for c in criticals or []:
                ev = str(c.get("event_id") or "")
                short = ev.split("::")[-1]
                if short and short in text:
                    rows[ev] = rec["row_lo"]
    _attach_critical(records, list(criticals or []), rows)
    placed = set()
    for name in ("l2", "l1", "raw"):
        for rec in records.get(name, {}).get("included") or []:
            for line in rec.get("critical_lines") or []:
                m = re.search(r"\[ev:([^\]]+)\]", str(line))
                if m:
                    placed.add(m.group(1))
    return records, placed


def _blob(duty):
    if isinstance(duty, str):
        return duty
    if isinstance(duty, dict):
        return " ".join(str(duty.get(k) or "") for k in ("id", "kind", "do", "note", "close", "text", "rules"))
    return str(duty or "")


def _is_summary_copy(duty, summary_due):
    if summary_due in (None, "", [], {}):
        return False
    if duty == summary_due:
        return True
    if isinstance(duty, dict) and duty.get("id") in ("summary_due", "l1_overdue"):
        return True
    if isinstance(duty, dict) and isinstance(summary_due, dict):
        if _is_raw_summary(duty) or "l1_package" in duty or "l2_package" in duty:
            return True
    if isinstance(duty, str) and isinstance(summary_due, str) and duty.strip() == summary_due.strip():
        return True
    if isinstance(duty, str) and isinstance(summary_due, dict):
        ask = str(summary_due.get("l1") or "")
        if ask and ask[:80] in duty:
            return True
    return False


def _is_raw_summary(duty):
    """A summary_due object parked in duties (no id). The field is the one copy."""
    if not isinstance(duty, dict) or duty.get("id") or duty.get("kind"):
        return False
    keys = set(duty)
    marks = {"l1", "l2", "l1_pending", "l1_source_event_ids", "l1_package", "l2_package"}
    if not (keys & marks):
        return False
    return keys <= marks | {"source_event_ids", "l2_pending", "l2_source_event_ids", "l2_source_l1_ids"}


def _hoist_raw_summary(resp):
    """One summary_due field. A raw object in duties is the same ask, even if shrunk."""
    if not isinstance(resp, dict):
        return
    found = None
    rest = []
    for d in resp.get("duties") or []:
        if _is_raw_summary(d):
            if found is None:
                found = d
            continue
        rest.append(d)
    if found is None:
        return
    if not resp.get("summary_due"):
        resp["summary_due"] = found
    resp["duties"] = rest


_CLOSE_HEAD = re.compile(
    r"^(?:куб:|vote:|L1:|L2:|missed:|закрой это действие|previous answer sent without seal:)"
)


def _echoes_rule(text, rules):
    s = (text or "").strip()
    if not s or not rules:
        return False
    for rule in rules:
        r = (rule or "").strip()
        if not r:
            continue
        if s == r or s.startswith("duty_rules_unchanged"):
            return True
        try:
            from app.duty_rules import diet_line
            if s == diet_line(r):
                return True
        except Exception:
            pass
        if "\n" in s:
            head, tail = s.split("\n", 1)
            if tail.strip() == r and _CLOSE_HEAD.match(head.strip()):
                return True
    return False


def collapse_rule_echoes(resp):
    """Keep one duty_rules object. Drop later copies and string echoes of its rules."""
    if not isinstance(resp, dict):
        return
    flat = []
    for d in resp.get("duties") or []:
        if isinstance(d, list):
            flat.extend(d)
        else:
            flat.append(d)
    seen = set()
    rules = []
    merged = None
    for d in flat:
        if not (isinstance(d, dict) and d.get("id") == "duty_rules"):
            continue
        if merged is None:
            merged = dict(d)
            merged["rules"] = []
        for r in d.get("rules") or []:
            if not isinstance(r, str):
                merged["rules"].append(r)
                continue
            s = r.strip()
            if not s or s in seen:
                continue
            seen.add(s)
            rules.append(s)
            merged["rules"].append(r)
    out = []
    placed = False
    for d in flat:
        if isinstance(d, dict) and d.get("id") == "duty_rules":
            if not placed and merged and merged.get("rules"):
                out.append(merged)
                placed = True
            continue
        if isinstance(d, str) and _echoes_rule(d, rules):
            continue
        out.append(d)
    resp["duties"] = out
    if placed and "duty_rules" in resp:
        resp.pop("duty_rules", None)


def dedupe_summary_due(resp):
    """Keep the summary_due field. Drop the same ask from duties."""
    sd = resp.get("summary_due")
    if not sd:
        return
    duties = []
    if isinstance(sd, dict):
        sd = dict(sd)
    for d in resp.get("duties") or []:
        if not _is_summary_copy(d, sd):
            duties.append(d)
            continue
        if isinstance(d, dict) and isinstance(sd, dict):
            for k in ("l1", "l1_pending", "l1_source_event_ids", "l1_package", "l2", "l2_pending", "l2_source_event_ids", "l2_source_l1_ids", "l2_package"):
                if d.get(k) and not sd.get(k):
                    sd[k] = d.get(k)
            if d.get("do") and not sd.get("l1"):
                sd["l1"] = d.get("do")
    resp["duties"] = duties
    resp["summary_due"] = sd


def _duty_kind(duty):
    if isinstance(duty, dict):
        did = str(duty.get("id") or "").strip().lower()
        if did in ("duty_rules", "duties_more"):
            return "other"
        if str(duty.get("source") or "").strip().lower() == "rate":
            return "vote"
        if did == "housekeeping" or str(duty.get("kind") or "").strip().lower() == "housekeeping":
            return "housekeeping"
    b = _blob(duty).lower()
    if "cube nudge:" in b:
        return "other"
    if "unsealed_gap" in b:
        return "unsealed"
    if "vote" in b or "cube_vote" in b or "vote_nothing" in b:
        return "vote"
    if "cube" in b:
        return "cube"
    if "l2" in b:
        return "l2"
    if "l1" in b or "summary" in b:
        return "l1"
    if "missed" in b:
        return "missed"
    return "other"


def _is_vote_reminder(duty):
    b = _blob(duty).lower()
    return "vote" in b and any(x in b for x in ("vote_nothing", "rule vote", "cube_vote", "проголосуй"))


def _is_l2_due(duty):
    b = _blob(duty).lower()
    return "l2" in b and any(x in b for x in ("due", "summary", "rule l2", "l2_summary"))


def _is_textbook(duty):
    b = _blob(duty).strip()
    return b.startswith("RULE ")


def _is_cube_duty(duty):
    b = _blob(duty).lower()
    return any(x in b for x in ("cube_harvest", "cube duty", "rule experience cube", "author cube core", "task cube", "cube_nothing"))


def _close_line(duty, n):
    kind = _duty_kind(duty)
    if kind == "cube":
        return "куб: опубликуй или cube_nothing, висит %d хода" % n
    if kind == "vote":
        return "vote: cube_vote или vote_nothing, висит %d хода" % n
    if kind == "l1":
        from app.duty_close import L1_FORM
        return "L1: close with " + L1_FORM
    if kind == "l2":
        from app.duty_close import L2_FORM
        return "L2: close with " + L2_FORM
    if kind == "missed":
        return "missed: пришли recap по каждому ref, висит %d хода" % n
    if kind == "unsealed":
        return "previous answer sent without seal: send recap"
    return "закрой это действие, висит %d хода" % n


def _shrink_core(text, core_sent):
    """CORE textbook once per session, then one line plus the cube id."""
    if _CORE not in (text or ""):
        return text, core_sent
    if not core_sent:
        return text, True
    m = _CUBE_ID.search(text)
    cid = m.group(0) if m else "cube"
    head = text.split(_CORE)[0].rstrip()
    line = "cube %s" % cid
    return (head + "\n" + line).strip() if head else line, True


def _nothing_open(resp, duties):
    if resp.get("summary_due"):
        return False
    for d in duties:
        b = _blob(d).lower()
        if any(k in b for k in ("missed_turns", "cube_harvest", "task cube", "profile_", "l1_overdue", "mandatory", "author cube core")):
            return False
    return True


def shape_duties(duties, summary_due=None, cube_applied=False, l1_just_saved=False, closed=None, trigger_id="", open_counts=None, core_sent=False):
    """Drop untriggered reminders. First line of what remains is the close action and the open counter."""
    closed = closed or {}
    counts = dict(open_counts or {})
    resp_like = {"summary_due": summary_due, "duties": list(duties or [])}
    _hoist_raw_summary(resp_like)
    dedupe_summary_due(resp_like)
    raw = list(resp_like["duties"])
    quiet = _nothing_open(resp_like, raw)
    out = []
    sent = bool(core_sent)
    trig = str(trigger_id or "")
    for d in raw:
        blob = _blob(d)
        if _is_vote_reminder(d) and not cube_applied:
            continue
        if l1_just_saved and _is_l2_due(d):
            continue
        if quiet and _is_textbook(d):
            continue
        kind = _duty_kind(d)
        if kind == "other":
            out.append(d)
            continue
        if kind == "cube" and _is_cube_duty(d):
            if trig and closed.get((trig, "cube")):
                continue
            if any(closed.get((ev, "cube")) and ev in blob for ev in _evs(blob)):
                continue
        if kind == "vote" and trig and closed.get((trig, "vote")):
            continue
        counts[kind] = int(counts.get(kind) or 0) + 1
        n = counts[kind]
        action = _close_line(d, n)
        if isinstance(d, str):
            body, sent = _shrink_core(d, sent)
            out.append(action + "\n" + body if body else action)
        elif isinstance(d, dict):
            item = dict(d)
            for fld in ("do", "note", "text"):
                if isinstance(item.get(fld), str):
                    item[fld], sent = _shrink_core(item[fld], sent)
            item["close"] = action
            out.append(item)
        else:
            out.append(action)
    return out, counts, sent, resp_like.get("summary_due")


def _evs(text):
    return re.findall(r"remember_\d+|grokexp_[0-9a-f]+", text or "")


def note_closed(db, user, trigger_id, kind):
    """Record cube_nothing / vote_nothing for one trigger (an L1 ev id). Ids only."""
    if not db or not trigger_id or kind not in ("cube", "vote"):
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "insert or replace into tp_closed(user_key, trigger_id, kind, t) values(?,?,?,?)",
                (_user_key(user), str(trigger_id)[:80], kind, _now()),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def closed_map(db, user):
    out = {}
    if not db:
        return out
    try:
        c = _db(db)
        try:
            for trig, kind in c.execute("select trigger_id, kind from tp_closed where user_key=?", (_user_key(user),)):
                out[(trig, kind)] = True
        finally:
            c.close()
    except Exception:
        return {}
    return out




def looks_done_hint(board, commits):
    """Optional. Match a todo item id, or a title slice such as 'T73 v2', to local commit subjects.

    Does not close anything. Empty when nothing matches.
    """
    hits = []
    for item in board or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "todo").strip().lower()
        if status not in ("todo", ""):
            continue
        iid = str(item.get("id") or "").strip()
        title = str(item.get("title") or "")
        created = _epoch(item.get("created_at"))
        if created is None:
            continue
        hashes = []
        for c in commits or []:
            sub = str(c.get("subject") or "")
            h = str(c.get("hash") or "")
            ts = _epoch(c.get("ts") if c.get("ts") is not None else c.get("time"))
            if not h or not sub or ts is None or not (created < ts):
                continue
            if iid and iid in sub:
                hashes.append(h)
                continue
            if _title_hit(title, sub):
                hashes.append(h)
        if hashes:
            label = iid or title[:24]
            hits.append("%s (%s)" % (label, ", ".join(hashes[:3])))
    if not hits:
        return ""
    return "looks done, close? " + "; ".join(hits[:3])


def _epoch(v):
    """Unix seconds. Missing or unreadable is None, and that commit or item does not hint."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+", s):
        return float(s)
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _title_hit(title, subject):
    sub = subject.lower()
    for m in re.finditer(r"T\d+\s*v\d+", title or "", re.I):
        if m.group(0).lower() in sub:
            return True
    for m in re.finditer(r"\bT\d+\b", title or ""):
        if re.search(r"\b%s\b" % re.escape(m.group(0)), subject):
            return True
    return False


_COMMITS = None


def local_commits(root="/root/skv-core", limit=40):
    """Read git log only when .git exists. Cached. Never raises. Does not invent hashes."""
    global _COMMITS
    if _COMMITS is not None:
        return _COMMITS
    _COMMITS = []
    try:
        if not os.path.isdir(os.path.join(root, ".git")):
            return _COMMITS
        import subprocess
        p = subprocess.run(
            ["git", "-C", root, "log", "-n", str(int(limit)), "--pretty=%h%x09%ct%x09%s"],
            capture_output=True, text=True, timeout=3,
        )
        if p.returncode != 0:
            return _COMMITS
        for line in (p.stdout or "").splitlines():
            h, ts, sub = (line.split("\t", 2) + ["", ""])[:3]
            if re.fullmatch(r"[0-9a-f]{7,40}", h or "") and re.fullmatch(r"\d+", ts or ""):
                _COMMITS.append({"hash": h, "subject": sub, "ts": int(ts)})
    except Exception:
        return _COMMITS
    return _COMMITS


_STEP_URGENCY = {
    "sensitive": 110,
    "l1": 100,
    "l2": 90,
    "reminder": 85,
    "profile": 80,
    "unsealed": 75,
    "profile_fact": 72,
    "missed": 70,
    "critical": 65,
    "cube": 60,
    "vote": 50,
    "housekeeping": 45,
    "search_as": 35,
    "draft_summary": 30,
}
_OVERDUE_RULE_RE = re.compile(
    r"(?i)\boverdue\s+duty\s+(l1|l2|profile|cube|vote|sensitive|critical)\b(?:\s*\(reminded\s+(\d+)\s+times\))?"
)
_HANG_PATTERNS = (
    re.compile(r"(?i)\breminded\s+(\d+)\s+times\b"),
    re.compile(r"(?i)\bturns\s+hanging:\s*(\d+)\b"),
    re.compile(r"(?i)\bhanging\s+(\d+)\s+turns?\b"),
    re.compile(r"(?i)(\d+)\s+rate\s+reminders\s+were\s+ignored\b"),
    re.compile(r"(?i)висит\s+(\d+)\s+ход"),
)




def _canon_kind(raw_kind):
    return "profile" if raw_kind == "profile_fact" else raw_kind








def _collect_step_duties(resp, closed_duty=None):
    closed = dict(closed_duty or {})
    if not isinstance(resp, dict):
        return []
    if resp.get("l1_closed") or resp.get("l1_snoozed"):
        closed["l1"] = True
    if resp.get("l2_closed") or resp.get("l2_snoozed"):
        closed["l2"] = True
    flat = []
    for d in resp.get("duties") or []:
        if isinstance(d, list):
            flat.extend(d)
        else:
            flat.append(d)
    candidates = []
    seen_pd = set()
    for d in flat:
        if isinstance(d, dict) and d.get("id") == "duty_rules":
            for r in d.get("rules") or []:
                if isinstance(r, str) and _OVERDUE_RULE_RE.search(r.strip()):
                    rk = _step_duty_kind(r)
                    ck = _canon_kind(rk)
                    if rk != "other" and not closed.get(ck):
                        candidates.append((ck, rk, r))
            continue
        rk = _step_duty_kind(d)
        if rk == "other":
            continue
        ck = _canon_kind(rk)
        if closed.get(ck):
            continue
        if isinstance(d, dict) and d.get("id"):
            seen_pd.add(str(d.get("id")))
        candidates.append((ck, rk, d))
    for pd in resp.get("profile_duties") or []:
        if not isinstance(pd, dict):
            continue
        did = str(pd.get("id") or "")
        if did and did in seen_pd:
            continue
        if not closed.get("profile"):
            candidates.append(("profile", "profile", pd))
    sd = resp.get("summary_due")
    if isinstance(sd, dict):
        if (sd.get("l1") or sd.get("l1_pending")) and not closed.get("l1"):
            candidates.append(("l1", "l1", sd))
        if (sd.get("l2") or sd.get("l2_pending")) and not closed.get("l2"):
            candidates.append(("l2", "l2", sd))
    built = resp.get("summary_build")
    if isinstance(built, dict) and not built.get("ok"):
        lvl = 2 if int(built.get("level") or 1) == 2 else 1
        bk = "l2" if lvl == 2 else "l1"
        if not closed.get(bk):
            candidates.append((bk, bk, built))
    for rem in resp.get("reminders") or []:
        if rem and not closed.get("reminder"):
            candidates.append(("reminder", "reminder", rem))
            break
    return candidates




def _clean_step_line(line, sensitive=None):
    out = " ".join(str(line or "").splitlines()).strip()
    try:
        from app.secret_scrub import scrub
        sens = sensitive if isinstance(sensitive, (list, tuple)) else ([x.strip() for x in str(sensitive or "").split("|") if x.strip()])
        out = scrub(out, sens)
    except Exception:
        pass
    return out




def _asks_past(message):
    return bool(re.search(r"(?i)\b(remember|recall|вчера|yesterday|неделю назад|a week ago|what did we)\b", message or ""))


def _trim_summary_words(text, limit=240):
    s = str(text or "")
    if len(s) <= limit:
        return s
    cut = s[:limit]
    sp = cut.rfind(" ")
    if sp >= limit // 2:
        return cut[:sp].rstrip(" ,;:-")
    return cut.rstrip()


def window_map(facts, window):
    rows = []
    if not window:
        return rows
    for f in facts or []:
        if not isinstance(f, dict) or not _in_window(f, window):
            continue
        text = str(f.get("fact") or "")
        layer = str(f.get("layer") or "")
        if text.startswith("[l1]") or layer == "l1":
            name = "l1"
        elif text.startswith("[l2]") or layer == "l2":
            name = "l2"
        else:
            continue
        rows.append({"layer": name, "ev": f.get("ev") or "", "time": f.get("time") or "", "text": _trim_summary_words(text, 240)})
    return rows


def _now():
    return datetime.utcnow().timestamp()


def _db(path):
    c = sqlite3.connect(path, timeout=10)
    c.execute(
        "create table if not exists tp_sess("
        "user_key text, session text, desk_h text, dig_h text, lang_h text, prof_h text,"
        "core_sent int, seen_json text, duty_json text, primary key(user_key, session))"
    )
    c.execute(
        "create table if not exists tp_used("
        "user_key text, chain text, turn_key text, fact_id text, t real)"
    )
    c.execute(
        "create table if not exists tp_closed("
        "user_key text, trigger_id text, kind text, t real, primary key(user_key, trigger_id, kind))"
    )
    return c


def _load_sess(db, user, session):
    empty = {"desk_h": "", "dig_h": "", "lang_h": "", "prof_h": "", "core_sent": 0, "seen": [], "duty": {}, "layer_shown": None, "layer_base": None, "last_at": 0, "empty_recap_step": 0, "last_l1_msg_key": ""}
    if not db:
        return empty, False
    try:
        c = _db(db)
        try:
            row = c.execute(
                "select desk_h, dig_h, lang_h, prof_h, core_sent, seen_json, duty_json from tp_sess where user_key=? and session=?",
                (_user_key(user), (session or "s")[:80]),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return empty, False
    if not row:
        return empty, False
    try:
        raw_seen = json.loads(row[5] or "[]")
    except Exception:
        raw_seen = []
    st_res = seen_state(raw_seen)
    if isinstance(st_res, (list, tuple)) and len(st_res) >= 2:
        turn_no, seen_seq = st_res[0], st_res[1]
    else:
        turn_no, seen_seq = 0, []
    seen_ids = [ev for ev, _s in (seen_seq or [])]
    layer_shown = None
    if isinstance(raw_seen, dict) and raw_seen.get("layer_shown") is not None:
        try:
            layer_shown = int(raw_seen.get("layer_shown"))
        except (TypeError, ValueError):
            layer_shown = None
    layer_base = None
    if isinstance(raw_seen, dict) and raw_seen.get("layer_base") is not None:
        try:
            layer_base = int(raw_seen.get("layer_base"))
        except (TypeError, ValueError):
            layer_base = None
    try:
        duty = json.loads(row[6] or "{}")
    except Exception:
        duty = {}
    return {
        "desk_h": row[0] or "",
        "dig_h": row[1] or "",
        "lang_h": row[2] or "",
        "prof_h": row[3] or "",
        "core_sent": int(row[4] or 0),
        "seen": seen_ids if isinstance(seen_ids, list) else [],
        "seen_seq": seen_seq if isinstance(seen_seq, list) else [],
        "turn": int(turn_no or 0),
        "duty": duty if isinstance(duty, dict) else {},
        "layer_shown": layer_shown,
        "layer_base": layer_base,
        "last_at": float((raw_seen or {}).get("last_at") or 0) if isinstance(raw_seen, dict) else 0,
        "empty_recap_step": int((raw_seen or {}).get("empty_recap_step") or 0) if isinstance(raw_seen, dict) else 0,
        "last_l1_msg_key": str((raw_seen or {}).get("last_l1_msg_key") or "") if isinstance(raw_seen, dict) else "",
        "housekeeping_cooldown_until": int((raw_seen or {}).get("housekeeping_cooldown_until") or 0) if isinstance(raw_seen, dict) else 0,
        "housekeeping_last_ack_at": float((raw_seen or {}).get("housekeeping_last_ack_at") or 0) if isinstance(raw_seen, dict) else 0,
        "l2_pkg_sig": str((raw_seen or {}).get("l2_pkg_sig") or "") if isinstance(raw_seen, dict) else "",
        "l2_pkg_turn": int((raw_seen or {}).get("l2_pkg_turn") or 0) if isinstance(raw_seen, dict) else 0,
        "last_compressed": bool((raw_seen or {}).get("last_compressed")) if isinstance(raw_seen, dict) else False,
        "last_step_one_at": float((raw_seen or {}).get("last_step_one_at") or 0) if isinstance(raw_seen, dict) else 0,
        "cap_seen": list((raw_seen or {}).get("cap_seen") or []) if isinstance(raw_seen, dict) else [],
        "cap_last_turn": int((raw_seen or {}).get("cap_last_turn") or 0) if isinstance(raw_seen, dict) else 0,
        "cap_streak": int((raw_seen or {}).get("cap_streak") or 0) if isinstance(raw_seen, dict) else 0,
        "cap_pending": bool((raw_seen or {}).get("cap_pending")) if isinstance(raw_seen, dict) else False,
    }, True


def seen_state(blob):
    """(turn, [(ev, turn_seen)]) from the stored seen_json.

    v2 is {"v": 2, "turn": N, "ids": [[ev, n], ...]}. A legacy flat list keeps only its last
    _SEEN_CAP ids, stamped turn 0, so they expire after _SEEN_TTL turns.
    """
    if isinstance(blob, dict):
        try:
            turn_no = int(blob.get("turn") or 0)
        except (TypeError, ValueError):
            turn_no = 0
        pairs = []
        for item in blob.get("ids") or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0]:
                try:
                    pairs.append((str(item[0]), int(item[1])))
                except (TypeError, ValueError):
                    continue
        return turn_no, pairs
    if isinstance(blob, list):
        return 0, [(str(x), 0) for x in blob[-_SEEN_CAP:] if x]
    return 0, []


def seen_active(seen_seq, turn_no, ttl=None):
    """Ids still held back on turn turn_no."""
    ttl = _SEEN_TTL if ttl is None else int(ttl)
    return [ev for ev, n in (seen_seq or []) if int(turn_no) - int(n) < ttl]


def seen_update(seen_seq, sent_ids, turn_no, ttl=None):
    """Drop expired pairs, stamp the ids sent now with turn_no. Newest last, capped."""
    ttl = _SEEN_TTL if ttl is None else int(ttl)
    keep = {}
    for ev, n in seen_seq or []:
        if int(turn_no) - int(n) < ttl:
            keep[ev] = max(int(n), keep.get(ev, -10 ** 9))
    for ev in sent_ids or []:
        if ev:
            keep.pop(str(ev), None)
            keep[str(ev)] = int(turn_no)
    pairs = sorted(keep.items(), key=lambda kv: kv[1])
    return pairs[-_SEEN_KEEP:]


def _seen_blob(st):
    if "seen_seq" in st:
        blob = {"v": 2, "turn": int(st.get("turn") or 0),
                "ids": [[ev, n] for ev, n in (st.get("seen_seq") or [])][-_SEEN_KEEP:]}
        if st.get("layer_shown") is not None:
            blob["layer_shown"] = int(st.get("layer_shown") or 0)
        if st.get("layer_base") is not None:
            blob["layer_base"] = int(st.get("layer_base") or 0)
        if st.get("last_at"):
            blob["last_at"] = float(st.get("last_at") or 0)
        if st.get("empty_recap_step"):
            blob["empty_recap_step"] = 1
        if st.get("last_l1_msg_key"):
            blob["last_l1_msg_key"] = str(st.get("last_l1_msg_key") or "")[:180]
        if st.get("housekeeping_cooldown_until"):
            blob["housekeeping_cooldown_until"] = int(st.get("housekeeping_cooldown_until") or 0)
        if st.get("housekeeping_last_ack_at"):
            blob["housekeeping_last_ack_at"] = float(st.get("housekeeping_last_ack_at") or 0)
        if st.get("l2_pkg_sig"):
            blob["l2_pkg_sig"] = str(st.get("l2_pkg_sig") or "")[:32]
        if st.get("l2_pkg_turn"):
            blob["l2_pkg_turn"] = int(st.get("l2_pkg_turn") or 0)
        if st.get("last_compressed"):
            blob["last_compressed"] = True
        if st.get("last_step_one_at"):
            blob["last_step_one_at"] = float(st.get("last_step_one_at") or 0)
        if st.get("cap_seen"):
            blob["cap_seen"] = list(st.get("cap_seen") or [])[-40:]
        if st.get("cap_last_turn"):
            blob["cap_last_turn"] = int(st.get("cap_last_turn") or 0)
        if st.get("cap_streak"):
            blob["cap_streak"] = int(st.get("cap_streak") or 0)
        if st.get("cap_pending"):
            blob["cap_pending"] = True
        return blob
    return list(st.get("seen") or [])[-_SEEN_CAP:]


def _save_sess(db, user, session, st):
    if not db:
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "insert or replace into tp_sess values(?,?,?,?,?,?,?,?,?)",
                (
                    _user_key(user), (session or "s")[:80],
                    st.get("desk_h") or "", st.get("dig_h") or "", st.get("lang_h") or "", st.get("prof_h") or "",
                    1 if st.get("core_sent") else 0,
                    json.dumps(_seen_blob(st)),
                    json.dumps(st.get("duty") or {}),
                ),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def store_used_facts(db, user, chain, turn_key, fact_ids):
    """Ids only. No message text."""
    if not db or not fact_ids:
        return
    try:
        c = _db(db)
        try:
            now = _now()
            uk = _user_key(user)
            for fid in fact_ids:
                fid = str(fid).split("::")[-1][:80]
                if not fid:
                    continue
                c.execute(
                    "insert into tp_used(user_key, chain, turn_key, fact_id, t) values(?,?,?,?,?)",
                    (uk, (chain or "")[:40], (turn_key or "")[:80], fid, now),
                )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def bare_ids(raw):
    """Ids from a string or a list. A string is split on commas, not into characters."""
    return [str(x).split("::")[-1] for x in _parse_ids(raw)]


def _parse_ids(raw):
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return [x.strip() for x in re.split(r"[,|\s]+", s) if x.strip()]


def _norm_eid(x):
    s = str(x or "").strip()
    return s.split("::")[-1] if s else ""


def _uniq_ids(raw):
    """Bare ids, prefixes stripped, duplicates collapsed. Never raises."""
    out, seen = [], set()
    try:
        for x in bare_ids(raw):
            if x and x not in seen:
                seen.add(x)
                out.append(x)
    except Exception:
        return []
    return out


def _lookup_event(eid, path):
    """True, False, or None when the file cannot answer. Read-only. Never creates a db."""
    if not eid or not path or not os.path.isfile(path):
        return None
    try:
        c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True)
        try:
            row = c.execute(
                "SELECT 1 FROM event_metadata WHERE event_id=? OR event_id LIKE ? LIMIT 1",
                (eid, "%::" + eid),
            ).fetchone()
        finally:
            c.close()
        return bool(row)
    except sqlite3.Error:
        return None


def _events_db_for(user, ctx):
    path = str((ctx or {}).get("events_db") or "")
    if path:
        return path
    if not user:
        return ""
    try:
        from app import shelves
        cand = os.path.join(shelves.BASE_DIR, shelves._name(user) + ".db")
        if os.path.isfile(cand):
            return cand
    except Exception:
        return ""
    return ""


def _l1_freeze_load(db, user, session):
    """Event ids frozen when the L1 reminder was sent. Empty if none."""
    if not db:
        return []
    try:
        c = _db(db)
        try:
            c.execute(
                "CREATE TABLE IF NOT EXISTS tp_l1_frozen("
                "user_key TEXT, session TEXT, ids_json TEXT, PRIMARY KEY(user_key, session))"
            )
            row = c.execute(
                "SELECT ids_json FROM tp_l1_frozen WHERE user_key=? AND session=?",
                (_user_key(user), (session or "s")[:80]),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return []
    if not row or not row[0]:
        return []
    try:
        return _uniq_ids(json.loads(row[0]))
    except Exception:
        return _uniq_ids(row[0])


def _l1_freeze_save(db, user, session, ids):
    if not db:
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "CREATE TABLE IF NOT EXISTS tp_l1_frozen("
                "user_key TEXT, session TEXT, ids_json TEXT, PRIMARY KEY(user_key, session))"
            )
            c.execute(
                "INSERT OR REPLACE INTO tp_l1_frozen VALUES(?,?,?)",
                (_user_key(user), (session or "s")[:80], json.dumps(_uniq_ids(ids))),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def resolve_l1_ids(agent_raw, shown_raw, stored_raw, auto_raw, events_path=""):
    """Ids for one L1 check.

    agent_raw may be a JSON list or a comma/space/newline string, with or
    without a user:: prefix. Duplicates collapse. The frozen reminder list
    is used when the agent sends nothing. This turn's own event is covered
    even when the agent could not know it yet. An id that is not in that
    window and not in the event file is reported and ignored.
    """
    agent = _uniq_ids(agent_raw)
    shown = _uniq_ids(shown_raw)
    stored = _uniq_ids(stored_raw)
    auto = _uniq_ids(auto_raw)
    basis = stored or shown
    known = set(basis) | set(auto)
    unknown = []
    for eid in agent:
        if eid in known:
            continue
        found = _lookup_event(eid, events_path) if events_path else None
        if found is False:
            unknown.append(eid)
    skip = set(unknown)
    from_frozen = [x for x in basis if x not in skip]
    from_agent = [x for x in agent if x not in skip]
    from_recap = [x for x in auto if x not in skip]
    used, seen = [], set()
    for eid in from_frozen + from_agent + from_recap:
        if eid not in seen:
            seen.add(eid)
            used.append(eid)
    if from_frozen:
        required = list(from_frozen)
    elif from_agent:
        required = list(from_agent)
    else:
        required = list(from_recap)
    return {
        "used": used,
        "required": required,
        "from_frozen": from_frozen,
        "from_agent": from_agent,
        "from_recap": from_recap,
        "unknown": unknown,
    }




def load_frozen_ids(db, user, session):
    """Frozen reminder ids. An empty path returns nothing and does not open a default db."""
    if not db:
        return []
    return _l1_freeze_load(db, user, session)


def pack_db_for_server():
    """Server-only pack path. Unit tests pass an explicit path instead of calling this."""
    env = (os.environ.get("SKV_TURN_PACK_DB") or "").strip()
    if env:
        return env
    parent = os.path.dirname(_DEFAULT_DB)
    if parent and os.path.isdir(parent):
        return _DEFAULT_DB
    return ""










def covered_with_recap(param_ids, recap_ids):
    """Union of ids the agent passed and this turn's recap ids.

    'user::ev' and bare 'ev' are the same id. Never raises.
    """
    try:
        out, seen = [], set()
        for raw in list(param_ids or []) + list(recap_ids or []):
            n = _norm_eid(raw)
            if n and n not in seen:
                seen.add(n)
                out.append(n)
        return out
    except Exception:
        try:
            return [str(x) for x in (param_ids or []) if str(x).strip()]
        except Exception:
            return []


def l1_ids_without_recap(raw, recap_ids):
    """Drop current-turn recap ids from an L1 source list. Never raises.

    A string stays a comma string. A list stays a list of bare ids.
    """
    try:
        ban = {_norm_eid(x) for x in (recap_ids or []) if _norm_eid(x)}
        kept = []
        for x in _parse_ids(raw):
            n = _norm_eid(x)
            if n and n not in ban:
                kept.append(n)
        if isinstance(raw, (list, tuple)):
            return kept
        return ",".join(kept)
    except Exception:
        return raw if raw is not None else ""


def _recap_ids_now(resp=None):
    """This turn's recap event ids: contextvar first, then the response field."""
    ids = []
    try:
        from app.rest_turn import current_recap_event_ids
        ids.extend(current_recap_event_ids() or [])
    except Exception:
        pass
    try:
        if isinstance(resp, dict) and resp.get("recap_event_ids"):
            ids.extend(_parse_ids(resp.get("recap_event_ids")))
    except Exception:
        pass
    return covered_with_recap([], ids)


def _exclude_current_recap(resp):
    """Remove this turn's recap ids from L1 required source lists. Never raises."""
    try:
        recap = _recap_ids_now(resp)
        if not recap or not isinstance(resp, dict):
            return recap
        due = resp.get("summary_due")
        if isinstance(due, dict) and due.get("l1_source_event_ids"):
            due = dict(due)
            due["l1_source_event_ids"] = l1_ids_without_recap(due.get("l1_source_event_ids"), recap)
            resp["summary_due"] = due
        duties = resp.get("duties")
        if isinstance(duties, list):
            changed = False
            new_d = []
            for d in duties:
                if isinstance(d, dict) and d.get("id") == "l1_overdue" and d.get("source_event_ids"):
                    d = dict(d)
                    d["source_event_ids"] = l1_ids_without_recap(d.get("source_event_ids"), recap)
                    changed = True
                new_d.append(d)
            if changed:
                resp["duties"] = new_d
        return recap
    except Exception:
        return []


def _gate(resp, key, stored, force):
    val = resp.get(key)
    if val in (None, "", [], {}):
        return stored or ""
    h = _hash(val)
    if not force and stored and h == stored:
        resp.pop(key, None)
        return stored
    return h


def apply_desk(resp, stored_hash, first, compressed):
    lines = list(DESK_LINES)
    h = _hash(lines)
    if first or compressed or not stored_hash:
        resp["desk"] = lines
        resp.pop("desk_delta", None)
        return h
    if h == stored_hash:
        resp.pop("desk", None)
        resp.pop("desk_delta", None)
        return h
    resp.pop("desk", None)
    resp["desk_delta"] = lines
    resp["desk_version"] = h
    return h


def recent_session_ids(user, session, n=_SESSION_TAIL):
    """Last n event ids of this session. Read-only. Empty if the shelf is missing. Never creates a db."""
    if not user or not session:
        return []
    try:
        from app import shelves
        path = os.path.join(shelves.BASE_DIR, shelves._name(user) + ".db")
        if not os.path.isfile(path):
            return []
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(event_metadata)")}
            if "session_id" not in cols or "event_id" not in cols:
                return []
            rows = c.execute(
                "SELECT event_id FROM event_metadata WHERE session_id=? ORDER BY rowid DESC LIMIT ?",
                (session, int(n)),
            ).fetchall()
        finally:
            c.close()
        return [r[0] for r in rows if r and r[0]]
    except Exception:
        return []






def _window_pack(ctx, user, window):
    if not user or not window:
        return []
    if "window_loader" in (ctx or {}):
        loader = ctx.get("window_loader")
        if not callable(loader):
            return []
        try:
            got = loader(user, window) or []
        except Exception:
            return []
        return [f for f in got if isinstance(f, dict) and not f.get("is_self") and f.get("ev")]
    return _load_window_shelf(user, window)


def mark_lines_from_raw(raw):
    """>>> and CRITICAL lines from an event body. The search fact has those lines removed."""
    lines = []
    for ln in str(raw or "").splitlines():
        s = ln.strip()
        if s.startswith(">>>") or s.startswith("CRITICAL:"):
            lines.append(s[:2000])
        if len(lines) >= 20:
            break
    return "\n".join(lines)


def _raw_mark_text(user, event_ids, events_db=""):
    ids = []
    for ev in event_ids or []:
        sid = str(ev or "").split("::")[-1].strip()
        if sid.startswith("remember_") or sid.startswith("critical_"):
            ids.append(sid)
    ids = list(dict.fromkeys(ids))[:40]
    if (not user and not events_db) or not ids:
        return ""
    try:
        path = str(events_db or "").strip()
        if not path and user:
            from app.memory_v2 import db_path
            path = db_path(user)
        if not path or not os.path.isfile(path):
            return ""
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3)
        try:
            lines = []
            owner = str(user or "")
            for sid in ids:
                row = c.execute(
                    "SELECT raw_dialogue FROM event_metadata WHERE event_id=? OR event_id=? LIMIT 1",
                    (sid, owner + "::" + sid),
                ).fetchone()
                if row and row[0]:
                    lines.append(mark_lines_from_raw(row[0]))
            return "\n".join(x for x in lines if x)
        finally:
            c.close()
    except Exception:
        return ""


def _is_secondary_chain(user, chain_id):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return False
    try:
        from app import memory_lines as _ml
        sc = _ml.chain_scope(None, None, user or "", ch)
        if sc is not None:
            return not bool(sc.get("is_primary"))
    except Exception:
        pass
    try:
        from app import board as _bd
        return not _bd.is_primary_chain(user or "", ch)
    except Exception:
        return ch not in ("main", "основная")


def _chain_sess(user, session, chain_id):
    base = str(session or "s")[:80]
    if not _is_secondary_chain(user, chain_id):
        return base
    ch = str(chain_id or "").strip()
    return ("%s::%s" % (base[:40], ch[:36]))[:80]


def finish(resp, ctx=None):
    """Apply the pack to a turn dict. Never raises. Returns the same dict."""
    try:
        return _finish(resp, ctx or {})
    except Exception:
        return resp


def _finish(resp, ctx):
    topic_query = str((ctx or {}).get("topic_query") or "")
    if isinstance(resp, dict):
        topic_query = str(resp.pop("_topic_query", "") or "") or topic_query
    if not isinstance(resp, dict):
        return resp
    _orig_facts = list(resp.get("facts") or []) if isinstance(resp.get("facts"), list) else []
    if resp.get("status") in (401, 403):
        return resp
    if resp.get("ok") is False and "facts" not in resp and "verdict" not in resp and "mode" not in resp:
        return resp
    if not any(k in resp for k in ("facts", "verdict", "mode", "duties", "desk")):
        return resp
    user = ctx.get("user") or ""
    session = ctx.get("session") or "s"
    chain_id = str(ctx.get("chain") or ctx.get("chain_id") or "").strip()
    is_secondary = _is_secondary_chain(user, chain_id)
    sess_key = _chain_sess(user, session, chain_id)
    message = ctx.get("message") or ""
    if "db" in ctx:
        db = ctx.get("db") or ""
    elif os.path.isdir(os.path.dirname(_DEFAULT_DB)):
        db = os.environ.get("SKV_TURN_PACK_DB") or _DEFAULT_DB
    else:
        db = ""
    compressed = bool(ctx.get("compressed"))
    compressed_at = str(ctx.get("compressed_at") or "")
    today = ctx.get("today")
    st, existed = _load_sess(db, user, sess_key)
    first = not existed
    penalize_ids = []
    if ctx.get("fresh_off"):
        recent_ids = []
    elif "own_fresh_ids" in ctx:
        # 17d is a score penalty, not a hard drop. Other actors are not in this set.
        penalize_ids = list(ctx.get("own_fresh_ids") or [])
        recent_ids = []
    elif "recent_ids" in ctx:
        recent_ids = ctx.get("recent_ids") or []
    elif compressed or compressed_at:
        recent_ids = []
    else:
        recent_ids = recent_session_ids(user, session)
    turn_no = int(st.get("turn") or 0) + 1
    seen_seq = list(st.get("seen_seq") or [])
    if "seen_fact_ids" in ctx:
        seen = ctx.get("seen_fact_ids") or []
        seen_seq = [(str(x), turn_no) for x in seen if x]
    elif compressed or compressed_at:
        seen = []
    else:
        seen = seen_active(seen_seq, turn_no)
    search_as = ctx.get("search_as") or ""
    if not search_as:
        try:
            from app.turn_context import current_plan
            search_as = (current_plan() or {}).get("search_as") or ""
        except Exception:
            search_as = ""
    try:
        if (os.environ.get("SKV_STABLE_FACTS") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.stable_facts import attach_facts
            resp["facts"] = attach_facts(resp.get("facts") or [], message, search_as, user)
    except Exception:
        pass
    seen_dropped = []
    facts = select_facts(
        resp.get("facts") or [],
        message=message,
        recent_ids=recent_ids,
        seen_fact_ids=seen,
        compressed=compressed,
        compressed_at=compressed_at,
        today=today,
        topic_query=topic_query,
        search_as=search_as,
        seen_out=seen_dropped,
        when=ctx.get("when"),
    )
    if not facts and seen_dropped:
        # The packed facts were all shown on recent turns: name them instead of an empty list.
        resp["facts_seen"] = seen_dropped[:3]
    else:
        resp.pop("facts_seen", None)
    records = ctx.get("records")
    criticals = ctx.get("criticals")
    if records and criticals:
        records, placed = nest_critical(records, criticals, ctx.get("rows"))
        resp["records"] = _public_records(records)
        facts = [f for f in facts if str(f.get("ev") or "").split("::")[-1] not in placed]
    window, wsrc = window_for_turn(message, ctx.get("when"), today=today)
    if window and user and (not is_secondary or "window_loader" in (ctx or {})):
        have = {str(f.get("ev") or "").split("::")[-1] for f in facts if isinstance(f, dict)}
        for extra in _window_pack(ctx, user, window):
            ev = str(extra.get("ev") or "").split("::")[-1]
            if not ev or ev in have or extra.get("is_self"):
                continue
            if not _in_window(extra, window):
                continue
            facts.append(extra)
            have.add(ev)
    if penalize_ids:
        try:
            try:
                from app import turn_diet17 as _d17p
            except ImportError:
                import turn_diet17 as _d17p
            facts = _d17p.penalize_own_fresh(
                facts, penalize_ids, ctx.get("topic_query") or message,
            )
        except Exception:
            pass
    resp["facts"] = facts
    try:
        from app.used_ev import note_delivered, note_used, note_turn_usage
        _ref = str(resp.get("event_id") or ctx.get("session") or "")
        note_delivered(_ref, facts)
        _ans = str(ctx.get("answer") or "")
        if _ans:
            note_used(_ref, _ans, used_fact_ids=ctx.get("used_fact_ids"))
        _hits = None
        _mem = resp.get("memory") if isinstance(resp.get("memory"), dict) else None
        if _mem and _mem.get("hits"):
            _hits = _mem.get("hits")
        elif facts:
            _hits = {}
            for _i, _f in enumerate(facts, 1):
                if isinstance(_f, dict):
                    _ev = str(_f.get("ev") or _f.get("event_id") or "")
                    if _ev:
                        _hits["m%d" % _i] = _ev
        note_turn_usage(str(ctx.get("session") or ""), _ref, ctx.get("used_ids"), _hits)
    except Exception:
        pass
    if window:
        resp["window"] = window
        mapped = window_map(facts, window)
        if mapped:
            resp["window_map"] = mapped
        else:
            resp.pop("window_map", None)
        ev = ""
        for f in facts:
            if _in_window(f, window) and f.get("ev"):
                ev = str(f.get("ev")).split("::")[-1]
                break
        resp["window_hint"] = "open full event %s / memory_search since=%s until=%s" % (
            ev or "<ev>", window["since"], window["until"])
        if wsrc == "guess":
            resp["window_guess"] = True
        else:
            resp.pop("window_guess", None)
    else:
        resp.pop("window", None)
        resp.pop("window_hint", None)
        resp.pop("window_map", None)
        resp.pop("window_guess", None)
    try:
        if _when_on() and wsrc == "guess" and getattr(resolve_window, "last_warning", ""):
            resp["window_warning"] = resolve_window.last_warning
        else:
            resp.pop("window_warning", None)
    except Exception:
        pass
    duty = str(ctx.get("duty") or "").strip().lower()
    reason = str(ctx.get("duty_reason") or "").strip()
    trigger = str(ctx.get("trigger_id") or "")
    if not trigger:
        ids = _parse_ids(ctx.get("source_event_ids"))
        trigger = ids[0] if ids else ""
    if duty == "cube_nothing" and reason and trigger:
        note_closed(db, user, trigger, "cube")
    if duty == "vote_nothing" and trigger:
        note_closed(db, user, trigger, "vote")
    closed = closed_map(db, user)
    if ctx.get("closed"):
        closed.update(ctx["closed"])
    prev_duty_counts = dict(st.get("duty") or {})
    _ref_k = str(ctx.get("msg_ref") or "").strip()
    _msg_k = re.sub(r"\s+", " ", str(ctx.get("message") or "").strip().lower())[:160]
    _l1_msg_key = ("ref:" + _ref_k) if _ref_k else (("msg:" + _msg_k) if _msg_k else "")
    _is_second_turn = bool(str(ctx.get("answer") or "").strip())
    _l1_just_here = bool(
        ctx.get("l1_just_saved")
        or str(ctx.get("l1_summary") or "").strip()
        or resp.get("_summary_posted")
        or resp.get("l1_closed")
    )
    if _l1_just_here and _l1_msg_key:
        st["last_l1_msg_key"] = _l1_msg_key
    slot = {}
    _pre_defer_sd = dict(resp.get("summary_due") or {}) if isinstance(resp.get("summary_due"), dict) else {}
    _ctx_reset = bool(ctx.get("context_reset"))
    _now_ts = float(ctx.get("now")) if ctx.get("now") is not None else time.time()
    _s1_cooldown = max(30, int(os.environ.get("SKV_STEP_ONE_COOLDOWN_SEC", "300") or "300"))
    _eff_compressed = bool(compressed)
    if (
        _eff_compressed
        and not first
        and not _ctx_reset
        and not compressed_at
        and bool(st.get("last_compressed"))
        and float(st.get("last_step_one_at") or 0) > 0
        and (_now_ts - float(st.get("last_step_one_at") or 0)) < _s1_cooldown
    ):
        _eff_compressed = False
    _idle_due = False
    _idle_since = 0.0
    try:
        from app.turn_layer import (
            build_idle_delta,
            cadence_slot,
            defer_summary_on_heavy_slot,
            idle_delta_due,
            suppress_same_turn_summary_due,
        )
        _idle_due, _idle_since = idle_delta_due(
            st, first=first, existed=existed, now=_now_ts,
        )
        # T154: full step_one fires ONLY on new session/first turn, compressed=true, or explicit context_reset=true.
        step_one = first or _eff_compressed or bool(compressed_at) or _ctx_reset
        if step_one:
            st["layer_base"] = turn_no
            st["last_step_one_at"] = _now_ts
        st["last_compressed"] = bool(compressed)
        if _idle_due and not step_one:
            _delta = build_idle_delta(
                user=user,
                since_ts=_idle_since,
                actor_id=str(ctx.get("actor") or ""),
                chain_id=str(ctx.get("chain") or ""),
                events_db=str(ctx.get("events_db") or ""),
                now=_now_ts,
            )
            if _delta:
                resp["idle_delta"] = _delta
            else:
                resp.pop("idle_delta", None)
        layer_base = int(st.get("layer_base") or st.get("layer_shown") or 0)
        slot = cadence_slot(turn_no, base_turn=layer_base, step_one=step_one)
        profile_due = bool(slot.get("profile"))
        project_due = bool(slot.get("project"))
        defer_summary_on_heavy_slot(resp, slot, step_one=step_one)
        if _is_second_turn and _l1_msg_key and st.get("last_l1_msg_key") == _l1_msg_key:
            suppress_same_turn_summary_due(resp)
    except Exception:
        step_one = first or _eff_compressed or bool(compressed_at) or _ctx_reset
        if step_one:
            st["last_step_one_at"] = _now_ts
        st["last_compressed"] = bool(compressed)
        profile_due = step_one
        project_due = step_one
    # Deduplicate unchanged l2_package across turns in the same session (re-send on step_one, change, or every 5 turns).
    _sd_cur = resp.get("summary_due")
    if isinstance(_sd_cur, dict) and isinstance(_sd_cur.get("l2_package"), dict):
        _l2p = _sd_cur["l2_package"]
        _l2_sig_src = json.dumps(
            {"ids": _l2p.get("source_l1_ids") or [], "n": len(_l2p.get("l1_blocks") or _l2p.get("items") or _l2p.get("blocks") or [])},
            sort_keys=True, ensure_ascii=False,
        )
        _l2_sig = hashlib.sha1(_l2_sig_src.encode("utf-8", "replace")).hexdigest()[:12]
        _last_l2_turn = int(st.get("l2_pkg_turn") or 0)
        if not step_one and st.get("l2_pkg_sig") == _l2_sig and _last_l2_turn > 0 and (turn_no - _last_l2_turn) < 5:
            _sd_cur = dict(_sd_cur)
            _sd_cur.pop("l2_package", None)
            _sd_cur["l2_package_cached"] = True
            resp["summary_due"] = _sd_cur
        else:
            st["l2_pkg_sig"] = _l2_sig
            st["l2_pkg_turn"] = turn_no
    shaped, counts, core_sent, sd = shape_duties(
        resp.get("duties") or [],
        summary_due=resp.get("summary_due"),
        cube_applied=bool(ctx.get("cube_applied")),
        l1_just_saved=bool(ctx.get("l1_just_saved")),
        closed=closed,
        trigger_id=trigger,
        open_counts=prev_duty_counts,
        core_sent=bool(st.get("core_sent")),
    )
    resp["duties"] = shaped
    if sd:
        resp["summary_due"] = sd
    elif "summary_due" in resp and not resp.get("summary_due"):
        resp.pop("summary_due", None)
    collapse_rule_echoes(resp)
    try:
        _exclude_current_recap(resp)
    except Exception:
        pass
    force_profile_echo = bool(profile_due) or bool(resp.get("profile_changed_by"))
    if profile_due:
        st["layer_shown"] = turn_no
        if user and not resp.get("profile_full"):
            try:
                from app import profile as _pf_all
                full_lines = _pf_all.all_active_lines(user, resp.get("active_project") or "", chain_id=str(ctx.get("chain") or ""))
                if full_lines:
                    resp["profile"] = full_lines
                    resp["profile_full"] = True
            except Exception:
                pass
    st["dig_h"] = _gate(resp, "profile_digest", st.get("dig_h"), force_profile_echo)
    st["lang_h"] = _gate(resp, "search_language_rule", st.get("lang_h"), force_profile_echo)
    st["prof_h"] = _gate(resp, "profile", st.get("prof_h"), force_profile_echo)
    st["desk_h"] = apply_desk(resp, st.get("desk_h"), first, compressed or bool(compressed_at))
    st["core_sent"] = 1 if core_sent else st.get("core_sent")
    sent_ids = [str(f.get("ev")) for f in facts if isinstance(f, dict) and f.get("ev")]
    if compressed or compressed_at:
        seen_seq = []
    st["seen_seq"] = seen_update(seen_seq, sent_ids, turn_no)
    st["turn"] = turn_no
    st["seen"] = [ev for ev, _n in st["seen_seq"]]
    used = _parse_ids(ctx.get("used_fact_ids"))
    if used:
        store_used_facts(db, user, ctx.get("chain") or "", str(resp.get("event_id") or session), used)
    if "board_hint" not in resp or not resp.get("board_hint"):
        commits = ctx.get("commits")
        if commits is None and resp.get("board"):
            commits = local_commits()
        hint = looks_done_hint(resp.get("board") or [], commits or [])
        if hint:
            resp["board_hint"] = hint
    closed_now = {}
    if duty in ("cube_nothing", "cube_harvest", "skills_harvest", "skills_none", "skills_skip"):
        if duty != "cube_nothing" or reason or not trigger:
            closed_now["cube"] = True
    if duty == "vote_nothing":
        closed_now["vote"] = True
    if duty == "l1_nothing":
        closed_now["l1"] = True
    if duty == "l2_nothing":
        closed_now["l2"] = True
    if duty == "sync_nothing":
        closed_now["sync"] = True
    if duty == "unsealed_gap_nothing":
        closed_now["unsealed"] = True
    try:
        from app import housekeeping as _hk
        if _hk.is_ack_duty(duty):
            _hk.handle_ack(duty, st, turn_no=turn_no, now=ctx.get("now"))
            closed_now["housekeeping"] = True
            resp["housekeeping_ack"] = True
            if isinstance(resp.get("duties"), list):
                resp["duties"] = [
                    d for d in resp["duties"]
                    if not (isinstance(d, dict) and str(d.get("id") or "") == "housekeeping")
                ]
        elif user and not _is_second_turn:
            _l2_done = bool(
                str(ctx.get("l2_summary") or "").strip()
                or resp.get("l2_closed")
                or ("l2" in (resp.get("saved_parts") or []))
            )
            _hk_duty = _hk.evaluate(
                user,
                active_project=str(ctx.get("active_project") or resp.get("active_project") or ""),
                chain_id=str(ctx.get("chain") or ""),
                state=st,
                turn_no=turn_no,
                l2_cycle=_l2_done,
                now=ctx.get("now"),
            )
            if _hk_duty:
                _cur_duties = list(resp.get("duties") or [])
                if not any(isinstance(d, dict) and d.get("id") == "housekeeping" for d in _cur_duties):
                    _cur_duties.append(_hk_duty)
                    resp["duties"] = _cur_duties
    except Exception:
        pass
    if duty.startswith("rule_") and len(reason) >= 3:
        closed_now[duty[5:]] = True
    danger_call = ""
    try:
        from app import t89_rules as _t89
        draft_l1 = str(ctx.get("l1_summary") or "").strip()
        draft_l2 = str(ctx.get("l2_summary") or "").strip()
        overdue = next((d for d in (resp.get("duties") or []) if isinstance(d, dict) and d.get("id") == "l1_overdue"), None)
        due = resp.get("summary_due")
        if due or draft_l1 or draft_l2 or overdue:
            if draft_l2 and not draft_l1:
                level = 2
            elif isinstance(due, dict) and due.get("l2") and not due.get("l1") and not draft_l1:
                level = 2
            else:
                level = 1
            recap_ids = _recap_ids_now(resp)
            auto_raw = list(recap_ids)
            for raw_eid in (resp.get("event_id"), ctx.get("event_id")):
                if raw_eid:
                    auto_raw.append(raw_eid)
            if isinstance(due, dict) and due.get("l1_source_event_ids"):
                shown_raw = due.get("l1_source_event_ids")
                id_where = "summary_due.l1_source_event_ids"
            elif isinstance(overdue, dict) and overdue.get("source_event_ids"):
                shown_raw = overdue.get("source_event_ids")
                id_where = "summary_build.source_event_ids"
            else:
                shown_raw = ""
                id_where = "summary_build.source_event_ids"
            ev_db = _events_db_for(user, ctx)
            frozen_raw = _l1_freeze_load(db, user, sess_key) if level == 1 else []
            win_ids, win_marks = [], []
            if not _uniq_ids(ctx.get("source_event_ids")) and not _uniq_ids(shown_raw) and not frozen_raw:
                try:
                    from app.duty_now import uncovered_window as _uncov_win
                    win_ids, win_marks = _uncov_win(user, level, events_db=ev_db, chain_id=chain_id or None)
                    if win_ids:
                        shown_raw = win_ids
                except Exception:
                    win_ids, win_marks = [], []
            resolved = resolve_l1_ids(
                ctx.get("source_event_ids"),
                shown_raw,
                frozen_raw,
                auto_raw,
                ev_db,
            )
            id_list = resolved["required"]
            basis_ids = set(resolved["from_frozen"] + resolved["from_agent"])
            used_set = set(resolved["used"])
            if basis_ids or ev_db:
                win_facts = [f for f in facts if isinstance(f, dict) and _norm_eid(f.get("ev")) in used_set]
            else:
                win_facts = [f for f in facts if isinstance(f, dict)]
            fact_marks = [mark_lines_from_raw(str(f.get("fact") or "")) for f in win_facts]
            material = "\n".join(x for x in fact_marks if x)
            mark_ids = [f.get("ev") for f in win_facts if f.get("ev")]
            mark_ids.extend(id_list)
            raw_marks = _raw_mark_text(user, mark_ids, events_db=ev_db)
            for extra_marks in (raw_marks, "\n".join(win_marks)):
                if extra_marks:
                    material = (material + "\n" + extra_marks).strip()
            draft = draft_l2 if level == 2 else draft_l1
            built = _t89.summary_build(level, draft or "", id_list, material, covered_ids=resolved["used"])
            if id_where == "summary_due.l1_source_event_ids":
                built["source_event_ids"] = "see summary_due.l1_source_event_ids"
                built["ready_call"] = _t89.summary_ready_call(level, "ids", where=id_where)
            built["ids_used"] = resolved["used"]
            built["ids_from_frozen"] = resolved["from_frozen"]
            built["ids_from_agent"] = resolved["from_agent"]
            built["ids_from_recap"] = resolved["from_recap"]
            if resolved["unknown"]:
                built["unknown_ids"] = resolved["unknown"]
                built["warning"] = "unknown ids ignored: " + ", ".join(resolved["unknown"])
            resp["summary_build"] = built
            if built.get("ok"):
                _l1_freeze_save(db, user, sess_key, [])
            elif level == 1 and _uniq_ids(shown_raw):
                _l1_freeze_save(db, user, sess_key, shown_raw)
        if ctx.get("load_portfolio") and first and user and not is_secondary and not isinstance(resp.get("portfolio"), dict):
            from app import shelves as _sh
            lines = _t89.portfolio_public(user, _sh.BASE_DIR, _sh._name)
            if lines:
                resp["portfolio"] = lines
        if _t89.is_dangerous(message):
            rows = []
            gate = _t89.danger_gate(message, {}, rows=rows)
            resp["danger"] = gate
            if gate.get("blocked"):
                danger_call = str(gate.get("ready_call") or "")
        actor = str(ctx.get("actor") or "").strip()
        if actor and ctx.get("harvest"):
            from app import first_connect_harvest as _fc
            turn_n = None
            user = str(ctx.get("user") or "").strip()
            if user:
                try:
                    found = _fc.actor_turns(user, actor)
                except Exception:
                    found = None
                if found:
                    turn_n = found
            hint = _fc.note_file(
                actor,
                event_id=str(resp.get("event_id") or ctx.get("event_id") or ""),
                path=ctx.get("harvest_db") or None,
                turn_n=turn_n,
            )
            if hint:
                resp["first_connect_harvest"] = hint["text"]
                resp["first_connect_scan"] = hint["scan"]
    except Exception:
        pass
    if ctx.get("auto_skip") or ctx.get("directive"):
        try:
            try:
                from app import turn_diet17 as _d17
            except ImportError:
                import turn_diet17 as _d17
            if ctx.get("directive"):
                fake = [{"fact": ln, "active_slice": True} for ln in (ctx.get("directive_lines") or []) if ln]
                resp["facts"] = _d17.fit_skip_facts(fake, None, [])
                resp["guardrails"] = _d17.GUARD_LINE
            else:
                _before_diet = list(resp.get("facts") or [])
                resp["facts"] = _d17.fit_skip_facts(resp.get("facts"), resp.get("board"), resp.get("duties"))
                _signal_removed(_before_diet, resp.get("facts"), "diet", _signal_on())
        except Exception:
            pass
    if ctx.get("search_skipped"):
        resp["search_skipped"] = True
        resp["search_skip_reason"] = ctx.get("search_skip_reason") or ""
    if ctx.get("diet_quota"):
        try:
            try:
                from app import turn_diet17 as _d17
            except ImportError:
                import turn_diet17 as _d17
            _before_quota = list(resp.get("facts") or [])
            _d17.apply_quotas(
                resp,
                long_delta=bool(ctx.get("long_delta")),
                message=ctx.get("diet_message") or message,
                tier=ctx.get("token_tier") or "",
            )
            _signal_removed(_before_quota, resp.get("facts"), "diet", _signal_on())
        except Exception:
            pass
    try:
        try:
            from app import turn_diet17 as _d17h
        except ImportError:
            import turn_diet17 as _d17h
        _d17h.attach_facts_hint(
            resp,
            message,
            skipped=bool(ctx.get("search_skipped") or ctx.get("auto_skip")),
            search_as=ctx.get("search_as") or "",
            skip_trivial=True,
        )
    except Exception:
        pass
    if not is_secondary:
        try:
            from app.components.recall_component import safety_net as _net
            _ids = ctx.get("recall_exclude") if "recall_exclude" in ctx else None
            _net(resp, user, message, l1_new=bool(ctx.get("l1_just_saved")), session_ids=_ids)
        except Exception:
            pass
    _built_fin = resp.get("summary_build") if isinstance(resp.get("summary_build"), dict) else None
    _l1_accepted_now = bool(
        ctx.get("l1_just_saved")
        and not resp.get("l1_error")
        and not (_built_fin is not None and not _built_fin.get("ok"))
    )
    if _l1_accepted_now:
        prev_duty_counts.pop("l1", None)
        _sd_fin = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
        if not (_sd_fin.get("l1") or _sd_fin.get("l1_package")):
            closed_now["l1"] = True
    # T154: when recap=[...] was submitted and saved (recap_saved > 0), recalculate/clear
    # unsealed_gaps duty before building guidance.mandatory / next_step for this same response.
    if int(resp.get("recap_saved") or 0) > 0:
        _rem_n = None
        _rem_duty = None
        if user:
            try:
                from app import seal_gap as _sg_recalc
                _rem_n, _rem_duty = _sg_recalc.open_duty(user, str(ctx.get("actor") or ""))
            except Exception:
                _rem_n, _rem_duty = None, None
        _cur_duties = list(resp.get("duties") or [])
        _had_unsealed = any(_step_duty_kind(d) == "unsealed" for d in _cur_duties)
        if _rem_n is not None and _rem_n > 0 and _rem_duty is not None:
            _filtered = [d for d in _cur_duties if _step_duty_kind(d) != "unsealed"]
            resp["duties"] = [_rem_duty] + _filtered
            resp["unsealed_gaps"] = int(_rem_n)
        elif _had_unsealed or int(resp.get("unsealed_gaps") or 0) > 0:
            resp["duties"] = [d for d in _cur_duties if _step_duty_kind(d) != "unsealed"]
            resp["unsealed_gaps"] = 0
            closed_now["unsealed"] = True
            prev_duty_counts.pop("unsealed", None)
        else:
            closed_now["unsealed"] = True
            prev_duty_counts.pop("unsealed", None)
    pre_settle_candidates = _collect_step_duties(resp, closed_duty=closed_now)
    pre_settle_kinds = {ck for ck, _rk, _it in pre_settle_candidates}
    nag = {}
    try:
        from app.duty_close import nag_counts as _nag_counts, settle
        settle(resp, ctx, db, user, session, turn_no)
        nag = _nag_counts(db, user, session, chain_id=chain_id)
    except Exception:
        pass
    if resp.get("l1_closed") or resp.get("l1_snoozed"):
        closed_now["l1"] = True
        prev_duty_counts.pop("l1", None)
        if _l1_msg_key and resp.get("l1_closed"):
            st["last_l1_msg_key"] = _l1_msg_key
    if resp.get("l2_closed") or resp.get("l2_snoozed"):
        closed_now["l2"] = True
    if ctx.get("_profile_closed") or resp.get("profile_applied"):
        if not any(ck == "profile" for ck, _rk, _it in _collect_step_duties(resp, closed_duty=closed_now)):
            closed_now["profile"] = True
    post_settle_kinds = {ck for ck, _rk, _it in _collect_step_duties(resp, closed_duty=closed_now)}
    active_kinds = (pre_settle_kinds | post_settle_kinds) - set(closed_now)
    if "l1" in active_kinds and "l2" in active_kinds and not nag.get("l2"):
        active_kinds.discard("l2")
    next_duty_counts = {}
    for ck in active_kinds:
        if ck in ("l1", "l2") and ck not in post_settle_kinds and nag.get(ck):
            next_duty_counts[ck] = max(int(prev_duty_counts.get(ck) or 0), int(nag[ck]))
        else:
            next_duty_counts[ck] = int(prev_duty_counts.get(ck) or 0) + 1
    st["duty"] = next_duty_counts
    try:
        from app.turn_layer import apply_payload as _layer_apply
        apply_payload_ctx = {
            "db": db,
            "user": user,
            "chain": ctx.get("chain") or "",
            "events_db": ctx.get("events_db") or "",
            "active_project": ctx.get("active_project") or resp.get("active_project") or "",
            "now": ctx.get("now"),
            "step_one": bool(step_one),
            "project_due": bool(project_due),
            "compressed": _eff_compressed or bool(compressed_at),
            "context_reset": _ctx_reset,
            "first": first,
            "today": today,
            "birthday_facts": ctx.get("birthday_facts") or [],
        }
        _layer_apply(resp, apply_payload_ctx)
    except Exception:
        pass
    try:
        from app import turn_reminders as _tr
        _tr.apply(
            resp, user, sess_key,
            note=ctx.get("note") or "-",
            reminder_status=ctx.get("reminder_status") or "",
            turn_n=turn_no,
            now=ctx.get("now"),
        )
    except Exception:
        pass
    resp["next_step"] = next_step_for(
        resp,
        message,
        closed_duty=closed_now,
        open_counts=next_duty_counts,
        nag_counts=nag,
        sensitive=ctx.get("sensitive"),
        search_as=ctx.get("search_as") or "",
    )
    has_duty_step = str(resp.get("next_step") or "").startswith(("close duty ", "reminder "))
    try:   # GB-33: short / pointer message without search_as -> ask the agent to resend with its reading
        from app.context_assembler import sa_nudge
        _nudge = sa_nudge(message, ctx.get("search_as"))
        if _nudge:
            if not has_duty_step:
                _cur = resp.get("next_step") or ""
                if isinstance(_cur, str):
                    resp["next_step"] = _clean_step_line((_nudge + " " + _cur).strip(), ctx.get("sensitive"))
            resp["search_as_needed"] = True
    except Exception as _e:
        print("[turn_pack] sa nudge skipped: %s" % type(_e).__name__, flush=True)
    try:
        if not has_duty_step and _when_on() and resp.get("window_guess"):
            cur = resp.get("next_step") or ""
            if isinstance(cur, str) and "when=" not in cur:
                resp["next_step"] = _clean_step_line((_WHEN_HINT + " " + cur).strip(), ctx.get("sensitive"))
    except Exception:
        pass
    if danger_call:
        resp["next_step"] = _clean_step_line(danger_call, ctx.get("sensitive"))
    elif not has_duty_step and "step_zero(light=true)" in str(resp.get("next") or ""):
        resp["next_step"] = _clean_step_line(str(resp.get("next") or ""), ctx.get("sensitive"))
    try:
        from app.turn_pack.steps import (
            apply_seal_violations,
            classify_guidance,
            detect_seal_violations,
        )
        _seal_extra = list(pre_settle_candidates)
        if not closed_now.get("l2") and (
            _pre_defer_sd.get("l2")
            or _pre_defer_sd.get("l2_pending")
            or int(nag.get("l2") or 0) >= 2
        ):
            _seal_extra.append(("l2", "l2", _pre_defer_sd or {"l2_pending": int(nag.get("l2") or 0)}))
        violations = detect_seal_violations(
            resp,
            closed_duty=closed_now,
            open_counts=next_duty_counts,
            nag_counts=nag,
            extra_candidates=_seal_extra,
        )
        apply_seal_violations(resp, violations)
        try:
            from app import drive_files as _df
            _cur_facts = list(resp.get("facts") or []) if isinstance(resp.get("facts"), list) else []
            _dh = _df.disconnected_hint_for_hits(user, _cur_facts + _orig_facts)
            if _dh:
                resp["drive_hint"] = _dh
        except Exception:
            pass
        resp["guidance"] = classify_guidance(
            resp,
            message=message,
            search_as=ctx.get("search_as") or "",
            closed_duty=closed_now,
            open_counts=next_duty_counts,
            nag_counts=nag,
            sensitive=ctx.get("sensitive"),
            danger_call=danger_call,
            violations=violations,
        )
        try:
            from app import capture_hints as _ch
            _cap_hint = _ch.suggest(
                resp=resp,
                ctx=ctx,
                st=st,
                turn_no=turn_no,
                is_step_one=bool(step_one or first or _eff_compressed or _ctx_reset),
                mandatory_count=len((resp.get("guidance") or {}).get("mandatory") or []),
            )
            if _cap_hint:
                _clean_cap = _clean_step_line(_cap_hint, sensitive=ctx.get("sensitive"))
                if _clean_cap:
                    resp["guidance"]["optional"].append(_clean_cap)
        except Exception:
            pass
    except Exception:
        pass
    _save_sess(db, user, sess_key, st)
    try:
        from app.t89_rules import pin_last as _pin
        _pin(resp, "next_step")
    except Exception:
        pass
    try:
        if (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.signal_log import flush as _sig_flush
            _sig_flush()
    except Exception:
        pass
    return resp


def _public_records(records):
    """Short list for the turn body. Bodies are not repeated; critical lines are."""
    out = []
    for name in ("l2", "l1"):
        for rec in (records.get(name) or {}).get("included") or []:
            lines = rec.get("critical_lines") or []
            if not lines and not rec.get("id"):
                continue
            out.append({
                "layer": name,
                "id": rec.get("id") or "",
                "critical_lines": lines,
            })
    return out
