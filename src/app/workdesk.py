"""T93-ORIENT: agent workdesk (helpers registry, desk summary, agent status alert, delta since last_msg_ref).

Additive. Every public function is fail-soft: on any error it returns an empty value and never raises.
Flag: SKV_WORKDESK_V1 (default on; 0/off/false disables every new section and hook).
"""
import os
import re
import sqlite3
from datetime import datetime, timezone

SILENCE_MIN = 30   # Deniz decided 30 (the spec table said 20)

_DDL = (
    "CREATE TABLE IF NOT EXISTS workdesk_helpers ("
    "helper_id TEXT PRIMARY KEY, name TEXT NOT NULL, where_path TEXT DEFAULT '', capabilities TEXT DEFAULT '', "
    "run_cmd TEXT DEFAULT '', limits_note TEXT DEFAULT '', best_for TEXT DEFAULT '', "
    "status TEXT DEFAULT 'active', updated_at TEXT DEFAULT '', chain_id TEXT DEFAULT '')"
)
# Generic seed rows: no server paths, no secrets. The owner edits them per account.
_DEFAULTS = (
    ("build", "Build", "coding agent session", "code, tests, refactors", "ask Build in its session",
     "weekly usage limit", "assigned coding work"),
    ("gemini_cli", "Gemini CLI", "CLI on the server", "review, batch analysis, drafts", "gemini -p \"...\"",
     "own quota; no shell", "second opinion, large text"),
    ("gemini_web", "Gemini web", "web chat (user pastes a file)", "deep review, design", "give the user a prompt file",
     "separate web quota", "hard design questions"),
    ("polza", "Polza", "paid API", "extra model access", "API call after user OK",
     "paid: ask the user first", "overflow when limits are out"),
    ("graphify", "Graphify", "code map tool", "code graph queries", "graphify query \"Q\" --graph <graph.json>",
     "read-only", "find code without opening whole files"),
)
_AGENT_COLS = (("status", "TEXT DEFAULT 'active'"), ("status_note", "TEXT DEFAULT ''"))
_STATUSES = ("active", "working", "waiting", "idle")


def enabled():
    raw = (os.environ.get("SKV_WORKDESK_V1", "1") or "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


def _silence_min():
    try:
        return max(1, int(os.environ.get("SKV_AGENT_SILENCE_MIN") or SILENCE_MIN))
    except Exception:
        return SILENCE_MIN


def _now(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _cols(conn, table):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def _tables(conn):
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return set()


def _clean(text, limit):
    try:
        from app.step_zero_light import _clean as _c
        return _c(text, limit)
    except Exception:
        s = re.sub(r"\s+", " ", str(text or "")).strip()
        return s if len(s) <= limit else s[: max(1, limit - 1)].rstrip() + "…"


def _open(uid, conn):
    """(connection, owned). Opens the account shelf when no connection is given."""
    if conn is not None:
        return conn, False
    from app import shelves
    return shelves.connect(uid), True


def ensure_agent_columns(conn):
    have = _cols(conn, "agents")
    if not have:
        return False
    for name, ddl in _AGENT_COLS:
        if name not in have:
            conn.execute("ALTER TABLE agents ADD COLUMN %s %s" % (name, ddl))
    return True


def _chain_scope(conn, uid, chain_id):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return None
    try:
        from app import memory_lines as _ml
        return _ml.chain_scope(conn, None, uid, ch)
    except Exception:
        return None


def ensure_helpers(conn):
    """Create workdesk_helpers and seed the default rows when the table is empty."""
    conn.execute(_DDL)
    if "chain_id" not in _cols(conn, "workdesk_helpers"):
        conn.execute("ALTER TABLE workdesk_helpers ADD COLUMN chain_id TEXT DEFAULT ''")
    if conn.execute("SELECT COUNT(*) FROM workdesk_helpers").fetchone()[0] == 0:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for hid, name, where, caps, run, limits, best in _DEFAULTS:
            conn.execute(
                "INSERT OR IGNORE INTO workdesk_helpers(helper_id,name,where_path,capabilities,run_cmd,limits_note,best_for,status,updated_at,chain_id)"
                " VALUES (?,?,?,?,?,?,?,'active',?,'')", (hid, name, where, caps, run, limits, best, now))
    conn.commit()


def helpers_block(uid, compact=False, conn=None, chain_id=None):
    """Helpers registry, one line each: name | where | best_for | run | limits."""
    try:
        c, owned = _open(uid, conn)
        try:
            ensure_helpers(c)
            scope = _chain_scope(c, uid, chain_id)
            rows = c.execute(
                "SELECT name, where_path, best_for, run_cmd, limits_note, coalesce(chain_id, '') FROM workdesk_helpers "
                "WHERE status IN ('active','trial') ORDER BY rowid").fetchall()
        finally:
            if owned:
                c.close()
        out = []
        for name, where, best, run, limits, row_ch in rows:
            if scope is not None and not scope["row_visible"](row_ch):
                continue
            if compact:
                out.append(_clean("%s | %s | %s" % (name, best, run), 80))
            else:
                out.append(_clean(" | ".join([name, where, best, run, limits]), 170))
            if len(out) >= 8:
                break
        return "\n".join(out)
    except Exception:
        return ""


def _folder_slugs(uid, chain_id=None):
    from app import board
    seen = []
    for i in board.items(uid, True, chain_id=chain_id):
        p = i.get("project") or "inbox"
        if i.get("kind") == "folder" and p not in seen:
            seen.append(p)
    return seen


def _folder_lines(uid, compact, chain_id=None):
    from app import board
    out = []
    for slug in _folder_slugs(uid, chain_id=chain_id)[:8]:
        line = board.project_folder_line(uid, slug, chain_id=chain_id)
        if compact:
            m = re.search(r"open:(\d+) tasks, (\d+) notes", line)
            line = "%s %st/%sn" % (slug, m.group(1), m.group(2)) if m else slug
        out.append(line)
    return out


def _age_min(ts, now):
    try:
        from app.step_zero_light import _parse_dt
        dt = _parse_dt(ts)
        return None if dt is None else max(0, int((now - dt).total_seconds() // 60))
    except Exception:
        return None


def _open_room(uid, conn):
    """Open account room DB (agents, access_registry) when conn is not provided; fallback to shelf."""
    if conn is not None:
        return conn, False
    try:
        from app.room.bridge import open_account
        c = open_account({"user_id": uid})
        if c is not None:
            return c, True
    except Exception:
        pass
    from app import shelves
    return shelves.connect(uid), True


def desk_summary(uid, chain_id=None, max_chars=1400, conn=None, compact=False, now=None):
    """Project folders, live agents and access names (never locators or secrets) in one block."""
    try:
        ch = str(chain_id or "").strip()
        if ch == "session":
            ch = ""
        c, owned = _open_room(uid, conn)
        try:
            now_dt = _now(now)
            parts = []
            try:
                folders = _folder_lines(uid, compact, chain_id=(ch or None))
            except Exception:
                folders = []
            if folders:
                parts.append(("projects: " + "; ".join(folders)) if compact else ("projects:\n" + "\n".join(folders)))
            if "agents" in _tables(c):
                have = _cols(c, "agents")
                sel = "name, last_seen_at" + (", status" if "status" in have else ", 'active'")
                where, args = "", ()
                if ch:
                    where, args = "WHERE chain_id=? ", (ch,)
                ag = []
                for name, seen, st in c.execute("SELECT %s FROM agents %sORDER BY last_seen_at DESC LIMIT 6" % (sel, where), args):
                    age = _age_min(seen, now_dt)
                    ag.append("%s %s%s" % (_clean(name, 20), st or "active", (" %dm" % age) if age is not None else ""))
                if ag:
                    parts.append("agents: " + "; ".join(ag))
            if "access_registry" in _tables(c) and ch:
                rows = c.execute(
                    "SELECT service, status FROM access_registry WHERE owner_id=? AND chain_id=? ORDER BY service LIMIT 8",
                    (uid, ch)).fetchall()
                if rows:
                    parts.append("access: " + "; ".join("%s:%s" % (_clean(s, 20), _clean(st, 10)) for s, st in rows))
        finally:
            if owned:
                c.close()
        text = "\n".join(parts)
        if len(text) > max_chars:
            text = text[: max(1, max_chars - 1)].rstrip() + "…"
        return text
    except Exception:
        return ""


def set_agent_status(uid, actor_id, status, note="", conn=None):
    """Update agents.status/status_note for one agent (by id or name). Never raises."""
    try:
        if not actor_id or status not in _STATUSES:
            return
        c, owned = _open_room(uid, conn)
        try:
            if not ensure_agent_columns(c):
                return
            _n = _clean(note, 120) if status == "waiting" else ""
            cur = c.execute("UPDATE agents SET status=?, status_note=? WHERE (id=? OR name=?) AND (status IS NOT ? OR status_note IS NOT ?)",
                            (status, _n, actor_id, actor_id, status, _n))
            if cur.rowcount:
                c.commit()
        finally:
            if owned:
                c.close()
    except Exception:
        pass


def agents_alert(uid, actor_id="", chain_id="", conn=None, now=None):
    """One line when a neighbour agent is waiting or silent > SILENCE_MIN on a doing task; else ''."""
    try:
        c, owned = _open_room(uid, conn)
        try:
            if "agents" not in _tables(c):
                return ""
            have = _cols(c, "agents")
            sel = "id, name, last_seen_at" + (", status, status_note" if "status" in have else ", 'active', ''")
            where, args = "WHERE id!=? AND name!=?", [actor_id or "", actor_id or ""]
            if chain_id:
                where += " AND chain_id=?"
                args.append(chain_id)
            rows = c.execute("SELECT %s FROM agents %s ORDER BY last_seen_at DESC LIMIT 12" % (sel, where), args).fetchall()
            for aid, name, seen, st, note in rows:
                if st == "waiting":
                    return _clean("%s waiting on %s" % (name, note or "an answer"), 90)
            now_dt = _now(now)
            limit = _silence_min()
            b_conn, b_owned = _open(uid, conn)
            try:
                if "board_items" not in _tables(b_conn):
                    return ""
                for aid, name, seen, st, note in rows:
                    age = _age_min(seen, now_dt)
                    if age is None or age <= limit:
                        continue
                    t = b_conn.execute(
                        "SELECT title FROM board_items WHERE status='doing' AND (removed IS NULL OR removed=0) "
                        "AND claimed_by IN (?,?) ORDER BY updated_at DESC LIMIT 1", (aid, name)).fetchone()
                    if t:
                        return _clean("%s silent %dm on %s" % (name, age, t[0]), 90)
            finally:
                if b_owned:
                    b_conn.close()
            return ""
        finally:
            if owned:
                c.close()
    except Exception:
        return ""


def delta_block(conn, last_msg_ref, max_chars=450, uid="", chain_id=None):
    """Events saved after last_msg_ref (up to 4) plus the latest L1 line."""
    try:
        ref = str(last_msg_ref or "").strip()
        if not ref:
            return ""
        use_conn, owned = conn, False
        if use_conn is None or "event_metadata" not in _tables(use_conn):
            if not uid:
                return ""
            use_conn, owned = _open(uid, None)
        try:
            if "event_metadata" not in _tables(use_conn):
                return ""
            scope = _chain_scope(use_conn, uid, chain_id)
            row = use_conn.execute("SELECT rowid FROM event_metadata WHERE event_id=? OR event_id LIKE ? LIMIT 1",
                                   (ref, "%::" + ref)).fetchone()
            if not row or (scope is not None and int(row[0]) not in scope["allowed_rowids"]):
                return "delta: ref not found; use memory_search"
            if scope is not None:
                after_rows = [
                    (rid, eid, ess) for rid, eid, ess in use_conn.execute(
                        "SELECT rowid, event_id, essence FROM event_metadata WHERE rowid>? ORDER BY rowid DESC", (row[0],)
                    ).fetchall()
                    if int(rid) in scope["allowed_rowids"]
                ]
                n = len(after_rows)
                recent = [(eid, ess) for _rid, eid, ess in after_rows[:4][::-1]]
            else:
                n = use_conn.execute("SELECT COUNT(*) FROM event_metadata WHERE rowid>?", (row[0],)).fetchone()[0]
                recent = use_conn.execute(
                    "SELECT event_id, essence FROM event_metadata WHERE rowid>? ORDER BY rowid DESC LIMIT 4", (row[0],)).fetchall()[::-1]
            lines = []
            for eid, ess in recent:
                lines.append("[ev:%s] %s" % (str(eid).split("::")[-1][-12:], _clean(ess, 70)))
            if n > 4:
                lines.append("+%d older missed" % (n - 4))
            if not lines:
                lines.append("nothing missed")
            if "summary_l1" in _tables(use_conn):
                l1_cols = _cols(use_conn, "summary_l1")
                fr_sel = "from_rowid" if "from_rowid" in l1_cols else "NULL"
                to_sel = "to_rowid" if "to_rowid" in l1_cols else "NULL"
                ch_sel = "coalesce(chain_id, '')" if "chain_id" in l1_cols else "''"
                sid_sel = "coalesce(session_id, '')" if "session_id" in l1_cols else "''"
                q = f"SELECT {sid_sel}, {fr_sel}, {to_sel}, {ch_sel}, summary_text FROM summary_l1 ORDER BY rowid DESC"
                if scope is None:
                    q += " LIMIT 1"
                for sid, fr, to, rch, stxt in use_conn.execute(q):
                    if scope is not None and not scope["summary_visible"]("summary_l1", sid, fr, to, rch):
                        continue
                    if stxt:
                        lines.append("L1: " + _clean(stxt, 100))
                    break
        finally:
            if owned and use_conn is not None:
                use_conn.close()
        text = "\n".join(lines)
        return text if len(text) <= max_chars else text[: max(1, max_chars - 1)].rstrip() + "…"
    except Exception:
        return ""


def light_sections(conn, uid, chain_id="", last_msg_ref="", desk_chars=300, helpers_chars=400, delta_chars=450):
    """Text block appended to step_zero(light): WORKDESK, HELPERS, optional DELTA. '' when off or empty."""
    try:
        if not enabled() or not uid:
            return ""
        out = []
        desk = desk_summary(uid, chain_id or None, desk_chars, conn=conn, compact=True)
        if desk:
            out.append("=== WORKDESK ===\n" + desk)
        hb = helpers_block(uid, compact=True, conn=conn, chain_id=chain_id or None)
        if hb:
            if len(hb) > helpers_chars:
                hb = hb[:helpers_chars].rsplit("\n", 1)[0]
            out.append("=== HELPERS (name | best for | run) ===\n" + hb)
        if last_msg_ref:
            d = delta_block(conn, last_msg_ref, delta_chars, uid=uid, chain_id=chain_id or None)
            if d:
                out.append("=== DELTA since %s ===\n%s" % (_clean(last_msg_ref, 24), d))
        return "\n\n".join(out)
    except Exception:
        return ""

def page_one_block(uid, chain_id="", conn=None):
    """Fuller desk + helpers text for step_zero page 1 (<= ~1900 chars). '' when off."""
    try:
        if not enabled() or not uid:
            return ""
        out = []
        desk = desk_summary(uid, chain_id or None, 1100, conn=conn)
        if desk:
            out.append("=== WORKDESK ===\n" + desk)
        hb = helpers_block(uid, compact=False, conn=conn, chain_id=chain_id or None)
        if hb:
            out.append("=== HELPERS (name | where | best for | run | limits) ===\n" + hb)
        return "\n\n".join(out)
    except Exception:
        return ""
