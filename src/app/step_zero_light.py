"""T83 light step_zero: compact one-page refresh (<=2500 chars) + per-(key, agent_id) state."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3

LIGHT_MAX_CHARS = 2500
PAUSE_HOURS = 6
L1_WINDOW_HOURS = 48
_DONE_STATUSES = ("done", "parked", "cancelled")
_RESET_STATES = ("compacted", "reset")
_LIGHT_NEXT = "light step_zero complete. Call turn on every user message; detail calls are listed per section."


def _now_dt(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(val) -> datetime | None:
    s = str(val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    return None


def _tables(conn) -> set:
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return set()


def _cols(conn, table: str) -> set:
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def _clean(text: str, limit: int) -> str:
    from app.memory_pack888 import mask
    s, _ = mask(re.sub(r"\s+", " ", str(text or "")).strip())
    return s if len(s) <= limit else s[: max(1, limit - 1)].rstrip() + "…"


def _ensure_state(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS agent_light_state ("
        "key_id TEXT NOT NULL, actor_id TEXT NOT NULL, profile_version TEXT DEFAULT '', "
        "profile_seq INTEGER DEFAULT 0, last_turn_at TEXT DEFAULT '', last_seen_at TEXT DEFAULT '', "
        "PRIMARY KEY (key_id, actor_id))"
    )


def _profile_meta(conn) -> tuple[str, int, int]:
    tabs = _tables(conn)
    ver, active_n, max_seq = "", 0, 0
    if "profile_rows" in tabs:
        cols = _cols(conn, "profile_rows")
        if {"status", "updated_at"}.issubset(cols):
            from app.profile import version as _prof_version
            ver = _prof_version(conn)
            active_n = int(conn.execute("SELECT COUNT(*) FROM profile_rows WHERE status='active'").fetchone()[0] or 0)
        else:
            rows = conn.execute("SELECT id FROM profile_rows ORDER BY id").fetchall()
            active_n, ver = len(rows), hashlib.sha1(json.dumps(rows).encode()).hexdigest()[:8]
    if "profile_log" in tabs:
        r = conn.execute("SELECT MAX(seq) FROM profile_log").fetchone()
        max_seq = int((r[0] if r else 0) or 0)
    return ver, max_seq, active_n


def get_agent_state(conn, key_id: str, actor_id: str) -> dict:
    empty = {"profile_version": "", "profile_seq": 0, "last_turn_at": "", "last_seen_at": ""}
    if conn is None or not key_id or not actor_id:
        return empty
    _ensure_state(conn)
    r = conn.execute(
        "SELECT profile_version, profile_seq, last_turn_at, last_seen_at FROM agent_light_state WHERE key_id=? AND actor_id=?",
        (key_id, actor_id),
    ).fetchone()
    return empty if not r else {"profile_version": r[0] or "", "profile_seq": int(r[1] or 0), "last_turn_at": r[2] or "", "last_seen_at": r[3] or ""}


def record_seen(conn, key_id: str, actor_id: str, now=None) -> dict:
    if conn is None or not key_id or not actor_id:
        return {}
    _ensure_state(conn)
    ver, seq, _n = _profile_meta(conn)
    stamp = _iso(_now_dt(now))
    conn.execute(
        "INSERT INTO agent_light_state (key_id, actor_id, profile_version, profile_seq, last_turn_at, last_seen_at) "
        "VALUES (?,?,?,?,'',?) ON CONFLICT(key_id, actor_id) DO UPDATE SET "
        "profile_version=excluded.profile_version, profile_seq=excluded.profile_seq, last_seen_at=excluded.last_seen_at",
        (key_id, actor_id, ver, seq, stamp),
    )
    conn.commit()
    return {"profile_version": ver, "profile_seq": seq, "last_seen_at": stamp}


def check_turn_signal(conn, key_id: str, actor_id: str, context_state: str = "normal", now=None) -> str:
    """Update last_turn_at per (key_id, actor_id); return one short hint if session looks reset."""
    if conn is None or not key_id or not actor_id:
        return ""
    _ensure_state(conn)
    now_dt = _now_dt(now)
    st = get_agent_state(conn, key_id, actor_id)
    prevs = [d for d in (_parse_dt(st.get("last_turn_at")), _parse_dt(st.get("last_seen_at"))) if d is not None]
    prev_ref = max(prevs) if prevs else None
    hint = ""
    if str(context_state or "").strip().lower() in _RESET_STATES:
        hint = "Context looks compacted: call step_zero(light=true) to reload short rules, profile diff, memory map and open items."
    elif prev_ref is not None and (now_dt - prev_ref) > timedelta(hours=PAUSE_HOURS):
        hrs = int((now_dt - prev_ref).total_seconds() // 3600)
        hint = "Pause >%dh (%dh since last turn): call step_zero(light=true) to reload short rules, profile diff, memory map and open items." % (PAUSE_HOURS, hrs)
    conn.execute(
        "INSERT INTO agent_light_state (key_id, actor_id, profile_version, profile_seq, last_turn_at, last_seen_at) "
        "VALUES (?,?,'',0,?,'') ON CONFLICT(key_id, actor_id) DO UPDATE SET last_turn_at=excluded.last_turn_at",
        (key_id, actor_id, _iso(now_dt)),
    )
    conn.commit()
    return hint


def _constitution_short() -> tuple[str, str]:
    from app import const_bind as _cb
    reg = _cb.registry()
    ver = reg.get("ver") or "0.000000"
    lines = ["=== CONSTITUTION v%s (full: constitution_get(page=1)) ===" % ver]
    for aid, full, short, _rx in _cb.ATOMS:
        lines.append("%s: %s" % (aid, full if len(full) <= 68 else (short or full[:65] + "…")))
    return "\n".join(lines[:15]), ver


def _profile_delta(conn, prev: dict) -> tuple[str, list[tuple[str, str]], str, str]:
    cur_ver, _seq, active_n = _profile_meta(conn)
    prev_ver, prev_seq, prev_seen = prev.get("profile_version") or "", int(prev.get("profile_seq") or 0), prev.get("last_seen_at") or ""
    tabs = _tables(conn)
    if "profile_rows" not in tabs or (active_n == 0 and not prev_ver):
        return "=== PROFILE v%s (0 active) ===" % (cur_ver or "none"), [], cur_ver, ""
    if prev_ver and prev_ver == cur_ver:
        return "=== PROFILE v%s (%d active, unchanged since v%s; full: step_zero(page=1)) ===" % (cur_ver, active_n, prev_ver), [], cur_ver, ""
    cols = _cols(conn, "profile_rows")
    has_upd, has_st = "updated_at" in cols, "status" in cols
    items, seen = [], set()
    if prev_ver:
        hdr = '=== PROFILE v%s (%d active, diff since v%s; detail: memory_search(query="prof:<id>")) ===' % (cur_ver, active_n, prev_ver)
        if "profile_log" in tabs:
            for pid, op, aj, bj in conn.execute(
                "SELECT profile_id, op, after_json, before_json FROM profile_log WHERE seq>? ORDER BY seq DESC LIMIT 40",
                (prev_seq,),
            ):
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                r = conn.execute("SELECT kind, text FROM profile_rows WHERE id=?", (pid,)).fetchone()
                if r:
                    kind, text = r[0] or "", r[1] or ""
                else:
                    try:
                        d = json.loads(aj or bj or "{}")
                    except Exception:
                        d = {}
                    kind, text = d.get("kind") or "", d.get("text") or ""
                items.append((pid, "[prof:%s] %s %s: %s" % (pid, op or "chg", kind, _clean(text, 70))))
        if has_upd:
            op_sql = "updated_at>?" if prev_seen else "updated_at>=?"
            rows = conn.execute("SELECT id, kind, text, status FROM profile_rows WHERE %s ORDER BY updated_at DESC, rowid DESC" % op_sql, (prev_seen,)).fetchall()
            if not rows and not items and prev_seen:
                rows = conn.execute("SELECT id, kind, text, status FROM profile_rows WHERE updated_at>=? ORDER BY updated_at DESC, rowid DESC LIMIT 6", (prev_seen,)).fetchall()
            for pid, kind, text, st in rows:
                if pid not in seen:
                    seen.add(pid)
                    items.append((pid, "[prof:%s] %s %s: %s" % (pid, st or "active", kind, _clean(text, 70))))
        return hdr, items, cur_ver, 'memory_search(query="prof:<id>")'
    hdr = '=== PROFILE v%s (%d active, top rules; full: step_zero(page=1) or memory_search(query="prof:<id>")) ===' % (cur_ver, active_n)
    where = "WHERE status='active'" if has_st else ""
    for pid, kind, text in conn.execute("SELECT id, kind, text FROM profile_rows %s ORDER BY CASE kind WHEN 'prohibition' THEN 0 WHEN 'rule' THEN 1 ELSE 2 END, rowid DESC" % where):
        items.append((pid, "[prof:%s] %s: %s" % (pid, kind, _clean(text, 70))))
    return hdr, items, cur_ver, 'step_zero(page=1) / memory_search(query="prof:<id>")'


def _memory_map(conn, now_dt: datetime) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]], int]:
    tabs, l2_items, l1_items, older_l1 = _tables(conn), [], [], 0
    cutoff = now_dt - timedelta(hours=L1_WINDOW_HOURS)
    if "summary_l2_blocks" in tabs:
        order = "ORDER BY COALESCE(to_rowid, id) DESC, id DESC" if "to_rowid" in _cols(conn, "summary_l2_blocks") else "ORDER BY id DESC"
        for bid, p0, p1, text in conn.execute("SELECT id, period_from, period_to, text FROM summary_l2_blocks " + order):
            head = next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")
            a, b = str(p0 or "")[:10], str(p1 or "")[:10]
            span = (" %s..%s" % (a, b)) if (a and b and a != b) else ((" %s" % (a or b)) if (a or b) else "")
            l2_items.append(("l2:%s" % bid, "L2 [l2:%s]%s: %s" % (bid, span, _clean(head, 76))))
    elif "summary_l2" in tabs:
        r = conn.execute("SELECT map_json FROM summary_l2 LIMIT 1").fetchone()
        if r and r[0]:
            l2_items.append(("l2:map", "L2 [l2:map]: %s" % _clean(str(r[0]), 90)))
    if "summary_l1" in tabs:
        has_c = "created_at" in _cols(conn, "summary_l1")
        for row in conn.execute("SELECT session_id, topic, summary_text%s FROM summary_l1 ORDER BY rowid DESC" % (", created_at" if has_c else "")):
            sid, topic, text, created = str(row[0] or ""), str(row[1] or ""), str(row[2] or ""), (str(row[3] or "") if has_c else "")
            ts = _parse_dt(created)
            if ts is not None and ts < cutoff:
                older_l1 += 1
                continue
            head = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            label = (("%s " % created[:16]) if created else "") + (("%s: " % _clean(topic, 24)) if topic else "")
            l1_items.append(("l1:%s" % sid, "L1 [l1:%s] %s%s" % (sid, label, _clean(head, 68))))
    return '=== MEMORY MAP (L2 headlines + 48h L1; detail: memory_search(query="...")) ===', l2_items, l1_items, older_l1


def _open_items(conn, extra_duties=None) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]]]:
    tabs, board_items, duty_items = _tables(conn), [], []
    if "board_items" in tabs:
        cols = _cols(conn, "board_items")
        want = [c for c in ("item_id", "kind", "title", "status", "removed", "priority", "waiting_for") if c in cols]
        if "item_id" in want:
            where = []
            if "removed" in want:
                where.append("(removed IS NULL OR removed=0)")
            if "status" in want:
                where.append("lower(COALESCE(status,'')) NOT IN ('done','parked','cancelled')")
            where_sql = ("WHERE " + " AND ".join(where) + " ") if where else ""
            order = "ORDER BY priority ASC, item_id ASC" if "priority" in want else "ORDER BY item_id ASC"
            for row in conn.execute("SELECT %s FROM board_items %s%s LIMIT 48" % (", ".join(want), where_sql, order)):
                rec = dict(zip(want, row))
                st = str(rec.get("status") or "").strip().lower()
                if rec.get("removed") or st in _DONE_STATUSES:
                    continue
                iid, wait = str(rec.get("item_id") or ""), _clean(rec.get("waiting_for") or "", 30)
                board_items.append(("board:%s" % iid, "[board:%s] %s: %s%s" % (iid, st or str(rec.get("kind") or "open"), _clean(rec.get("title") or "", 72), (" (wait: %s)" % wait) if wait else "")))
    if "profile_duties" in tabs and {"id", "kind", "status"}.issubset(_cols(conn, "profile_duties")):
        cols = _cols(conn, "profile_duties")
        ev_c, sig_c = ("event_id" if "event_id" in cols else "''"), ("signal" if "signal" in cols else "''")
        for did, kind, ev, sig in conn.execute("SELECT id, kind, %s, %s FROM profile_duties WHERE status='open' ORDER BY rowid ASC" % (ev_c, sig_c)):
            sev = str(ev or "").split("::")[-1]
            duty_items.append(("duty:%s" % did, "[duty:%s] %s%s%s" % (did, kind, (" [ev:%s]" % sev) if sev else "", (" " + _clean(sig or "", 48)) if sig else "")))
    for i, d in enumerate(extra_duties or []):
        if isinstance(d, dict):
            did = str(d.get("id") or d.get("kind") or ("d%d" % i))
            duty_items.append(("duty:%s" % did, "[duty:%s] %s" % (did, _clean(d.get("do") or d.get("note") or d.get("text") or str(d), 72))))
        elif str(d or "").strip():
            duty_items.append(("duty:x%d" % i, "[duty] %s" % _clean(str(d), 72)))
    return "=== OPEN ITEMS (board_list() / turn to resolve) ===", board_items, duty_items


def _fit_section(hdr: str, items: list[tuple[str, str]], budget: int, detail: str, extra_omitted: int = 0, max_items: int | None = None) -> str:
    if not items and not extra_omitted:
        return hdr
    lines = [hdr] if hdr else []
    min_n, shown, total, omitted = len(lines), 0, len(items), []
    cap_n = total if max_items is None else min(total, max_items)
    for idx, (_iid, line) in enumerate(items):
        if idx >= cap_n:
            omitted.extend(x[0] for x in items[idx:])
            break
        reserve = 68 if ((total - idx - 1) + extra_omitted) > 0 else 0
        if len("\n".join(lines + [line])) + reserve <= budget:
            lines.append(line)
            shown += 1
        else:
            omitted.extend(x[0] for x in items[idx:])
            break
    omitted_n = (total - shown) + extra_omitted
    if omitted_n > 0:
        sample = ",".join(omitted[:4])
        tail = "+%d more (%s%s)" % (omitted_n, ("ids: %s; " % sample) if sample else "", detail)
        if len("\n".join(lines + [tail])) <= budget:
            lines.append(tail)
        else:
            short = "+%d more (%s)" % (omitted_n, detail)
            while len(lines) > min_n and len("\n".join(lines + [short])) > budget:
                lines.pop()
                omitted_n += 1
                short = "+%d more (%s)" % (omitted_n, detail)
            lines.append(short[: max(20, budget - len("\n".join(lines)) - (1 if lines else 0))])
    return "\n".join(lines)


def _fit_pair(hdr: str, a: list[tuple[str, str]], b: list[tuple[str, str]], budget: int, detail: str, extra_omitted: int = 0) -> str:
    if not a and not b and not extra_omitted:
        return hdr
    if a and b:
        inner = max(80, budget - len(hdr) - 1)
        a_out = _fit_section("", a, inner // 2, detail).lstrip("\n")
        b_out = _fit_section("", b, max(60, inner - len(a_out) - (1 if a_out else 0)), detail, extra_omitted=extra_omitted).lstrip("\n")
        return "\n".join([hdr] + [p for p in (a_out, b_out) if p])
    return _fit_section(hdr, a or b, budget, detail, extra_omitted=extra_omitted)


def _clip_on_line(text: str, max_chars: int) -> str:
    """Keep the hard cap on a newline so a section line is not cut in the middle."""
    if max_chars < 1 or len(text) <= max_chars:
        return text
    room = max_chars - 1
    if room < 1:
        return text[:max_chars]
    cut = text[:room]
    nl = cut.rfind("\n")
    if nl > 0:
        head = cut[:nl].rstrip()
        if head:
            return head + "…"
    return cut.rstrip() + "…"


def build_light_pack(conn, key_id: str = "", actor_id: str = "", now=None, extra_duties=None, max_chars: int = LIGHT_MAX_CHARS, uid: str = "", chain_id: str = "", last_msg_ref: str = "") -> dict:
    """Build single-page light step_zero pack (<= max_chars) and snapshot agent_light_state."""
    now_dt = _now_dt(now)
    prev = get_agent_state(conn, key_id, actor_id) if (conn is not None and key_id and actor_id) else {}
    const_text, const_ver = _constitution_short()
    prof_hdr, prof_items, cur_pver, prof_detail = _profile_delta(conn, prev)
    map_hdr, l2_items, l1_items, older_l1 = _memory_map(conn, now_dt)
    open_hdr, board_items, duty_items = _open_items(conn, extra_duties=extra_duties)

    sep = "\n\n"
    extra = ""
    try:   # T93-ORIENT: WORKDESK / HELPERS / DELTA take their share of max_chars; the rest shrinks to fit
        if uid:
            from app import workdesk as _wd
            extra = _wd.light_sections(conn, uid, chain_id, last_msg_ref)
    except Exception:
        extra = ""
    body_max = max(250, int(max_chars) - ((len(extra) + len(sep)) if extra else 0))
    rem = max(300, body_max - len(const_text) - 3 * len(sep))
    prof_text = _fit_section(prof_hdr, prof_items, min(rem // 3, max(120, rem - 500)), prof_detail or "step_zero(page=1)", max_items=(None if prev.get("profile_version") else 4))
    rem2 = max(200, rem - len(prof_text))
    map_text = _fit_pair(map_hdr, l2_items, l1_items, int(rem2 * 0.58), "memory_search(query=...)", extra_omitted=older_l1)
    open_text = _fit_pair(open_hdr, board_items, duty_items, max(100, rem2 - len(map_text)), "board_list() / turn")

    text = sep.join([const_text, prof_text, map_text, open_text])
    text = _clip_on_line(text, body_max)
    if extra:
        text = _clip_on_line(text + sep + extra, int(max_chars))
    if conn is not None and key_id and actor_id:
        record_seen(conn, key_id, actor_id, now=now_dt)
    return {
        "ok": True, "light": True, "page": 1, "total_pages": 1, "done": True, "text": text,
        "next": _LIGHT_NEXT, "constitution_version": const_ver,
        "profile_version": cur_pver, "prev_profile_version": prev.get("profile_version") or "", "error": "",
    }
