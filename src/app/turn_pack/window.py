"""Date window for a turn message. Bodies moved unchanged from turn_pack.py."""
from __future__ import annotations


def _pull_core():
    from . import core as _core
    g = globals()
    for key, val in vars(_core).items():
        if key.startswith("__"):
            continue
        g[key] = val


_pull_core()
del _pull_core

def msk_today(now=None):
    if isinstance(now, date) and not isinstance(now, datetime):
        return now
    if now is None:
        if _MSK is not None:
            return datetime.now(_MSK).date()
        return datetime.utcnow().date()
    if isinstance(now, datetime):
        if now.tzinfo is None and _MSK is not None:
            return now.replace(tzinfo=_MSK).date()
        if now.tzinfo is not None and _MSK is not None:
            return now.astimezone(_MSK).date()
        return now.date()
    return now


def _iso(d):
    return d.isoformat()


def _parse_explicit(text, today):
    m = _ISO.search(text or "")
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = _NAMED.search(text or "")
    if m:
        mon = _MON.get(m.group(2).lower())
        if mon:
            try:
                return date(int(m.group(3)), mon, int(m.group(1)))
            except ValueError:
                pass
    # A bare decimal (1.5, 3.5) or a size (1.5 KB, 5 КБ) is not a calendar day.
    # A real short date has a 2-digit month (14.11, 3.05, 19.10) or an explicit year.
    for m in _DMY.finditer(text or ""):
        dd_s, mm_s, yy = m.group(1), m.group(2), m.group(3)
        if _UNIT_AFTER.match((text or "")[m.end():]):
            continue
        if _NUM_BEFORE.search((text or "")[max(0, m.start() - 3):m.start()]):
            continue
        if re.match(r"[.,]\d", (text or "")[m.end():]):
            continue
        if not yy and len(mm_s) != 2:
            continue
        dd, mm = int(dd_s), int(mm_s)
        if yy:
            year = int(yy)
            if year < 100:
                year += 2000
        else:
            year = today.year
        try:
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return date(year, mm, dd)
        except ValueError:
            continue
    return None


def date_window(message, today=None):
    """MSK window for a time phrase. None when the message has no time reference.

    yesterday / позавчера: that calendar day (since=until).
    a week ago / неделю назад: today-7 ± 3 days.
    An explicit date: that day ± 1, rank false (14.11 decision).
    """
    today = msk_today(today)
    text = message or ""
    low = text.lower()
    explicit = _parse_explicit(text, today)
    if re.search(r"\byesterday\b|\bвчера\b", low) and explicit is None:
        day = today - timedelta(days=1)
        return {"label": "yesterday", "since": _iso(day), "until": _iso(day), "rank": False}
    if re.search(r"позавчера|day before", low) and explicit is None:
        day = today - timedelta(days=2)
        return {"label": "day_before", "since": _iso(day), "until": _iso(day), "rank": False}
    if re.search(r"a week ago|неделю назад|last week|на прошлой неделе", low) and explicit is None:
        center = today - timedelta(days=7)
        return {
            "label": "week_ago",
            "since": _iso(center - timedelta(days=3)),
            "until": _iso(center + timedelta(days=3)),
            "rank": True,
        }
    if explicit is not None:
        return {
            "label": "date",
            "since": _iso(explicit - timedelta(days=1)),
            "until": _iso(explicit + timedelta(days=1)),
            "rank": False,
        }
    return None


def resolve_window(message, when, today=None):
    """(window or None, source). source is opt_out, agent, guess, or none.

    when=\"-\" opts out of the word guess. A dict {since, until} is validated
    with search_window.parse. A bad explicit when is ignored (last_warning)
    and the word guess is used. This does not read SKV_WHEN.
    """
    resolve_window.last_warning = ""
    try:
        if isinstance(when, str):
            text = when.strip()
            if text == "-":
                return None, "opt_out"
            if text.startswith("{"):
                try:
                    when = json.loads(text)
                except Exception:
                    resolve_window.last_warning = "when ignored: invalid json"
                    when = "invalid"
            elif text:
                resolve_window.last_warning = "when ignored: unrecognized"
                when = "invalid"
            else:
                when = None
        if isinstance(when, dict):
            if not any(str(when.get(k) or "").strip() for k in ("since", "until", "date")):
                when = None
            else:
                try:
                    from app.search_window import parse
                    parsed = parse(date=when.get("date"), since=when.get("since"), until=when.get("until"))
                except Exception as exc:
                    resolve_window.last_warning = "when ignored: %s" % type(exc).__name__
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("window_set") and (parsed.get("since") or parsed.get("until")):
                    return {
                        "since": parsed.get("since"),
                        "until": parsed.get("until"),
                        "label": "agent",
                        "rank": True,
                    }, "agent"
                if not resolve_window.last_warning:
                    resolve_window.last_warning = "when ignored: empty window"
        elif when not in (None, "", "invalid"):
            resolve_window.last_warning = "when ignored: unrecognized"
        window = date_window(message, today=today)
        if window:
            return window, "guess"
        return None, "none"
    except Exception:
        try:
            window = date_window(message, today=today)
        except Exception:
            return None, "none"
        if window:
            return window, "guess"
        return None, "none"


def _spread(rows, n):
    rows = list(rows or [])
    if len(rows) <= n:
        return rows
    if n <= 1:
        return rows[:1]
    if n == 2:
        return [rows[0], rows[-1]]
    mid = rows[len(rows) // 2]
    return [rows[0], mid, rows[-1]]


def _load_window_shelf(user, window):
    """2-3 events plus the L1/L2 that cover them. Never creates an account db."""
    if not user or not window:
        return []
    try:
        from app import shelves
        path = os.path.join(shelves.BASE_DIR, shelves._name(user) + ".db")
        if not os.path.isfile(path):
            return []
        from app.search_window import collect
        bounds = {
            "since": window.get("since"), "until": window.get("until"),
            "since_kind": "date", "until_kind": "date", "window_set": True,
        }
        rows = [r for r in collect(user, bounds, db=path) if (r.get("content") or "").strip()]
        picked = _spread(rows, 3)
        if not picked:
            return []
        facts = []
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            ids = [r["id"] for r in picked]
            qmarks = ",".join("?" * len(ids))
            rids = [r[0] for r in conn.execute(
                "SELECT rowid FROM event_metadata WHERE event_id IN (%s)" % qmarks, ids)]
            l1s, l2s = [], []
            if rids:
                lo, hi = min(rids), max(rids)
                try:
                    l1s = conn.execute(
                        "SELECT session_id, topic, summary_text FROM summary_l1 "
                        "WHERE to_rowid >= ? AND from_rowid <= ? LIMIT 2",
                        (lo, hi),
                    ).fetchall()
                except Exception:
                    l1s = []
                try:
                    l2s = conn.execute(
                        "SELECT id, text FROM summary_l2_blocks "
                        "WHERE to_rowid >= ? AND from_rowid <= ? AND source != 'legacy_summary_l2' LIMIT 2",
                        (lo, hi),
                    ).fetchall()
                except Exception:
                    l2s = []
        finally:
            conn.close()
        stamp = str(picked[0].get("date") or "")[:16]
        for sess, topic, text in l1s:
            body = ("%s: %s" % (topic or "", text or "")).strip(": ").strip()
            if body:
                facts.append({
                    "ev": "l1:%s" % (sess or "win"), "time": stamp,
                    "fact": "[l1] " + body[:400], "layer": "l1",
                })
        for lid, text in l2s:
            if text:
                facts.append({
                    "ev": "l2:%s" % lid, "time": stamp,
                    "fact": "[l2] " + str(text)[:400], "layer": "l2",
                })
        for r in picked:
            facts.append({
                "ev": str(r.get("id") or "").split("::")[-1],
                "time": str(r.get("date") or "")[:16],
                "fact": str(r.get("content") or "")[:400],
                "layer": "event",
            })
        return [f for f in facts if f.get("ev") and f.get("fact")]
    except Exception:
        return []


