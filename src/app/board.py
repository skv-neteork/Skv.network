"""Per-account pinned board for agents: tasks (with subtasks), resources ([vault:name] refs only), notes.
Statuses: todo | doing | blocked | done | parked  (old open/in_progress/closed are migrated / accepted as aliases).
Fields: title, body, priority (1 high, 2 normal, 3 low), parent_id (subtask of), waiting_for (who/what blocks it,
"user" = waiting for the user), result (required for done), result_event (the turn event that closed it).
Sent with /memory recall (first recall of a session, every board_every recalls, or when it changed).
Config (memory_config.json): board_enabled (true), board_tokens (500), board_every (10)."""
import hashlib, json, os, re, uuid
from app import shelves as _sh

KINDS = ("folder", "map", "task", "resource", "note")
BOARD_OPEN_TASK_CAP = max(1, int(os.environ.get("SKV_BOARD_OPEN_TASK_CAP", "15") or "15"))
# Constitution pin (CUBE 05 v14 "PINNED TODO"): one never-closed note per account; done/park/remove are refused.
PIN_TURN_KEY = "pin_turn"
PIN_TURN_ID = "n_pin_turn"
PIN_TURN_SHORT = 'Call SKV turn before every reply, even short ones, including during browser/tool-heavy work.'
PIN_TURN_TITLE = "PINNED: Call SKV turn before every reply, even short ones, including during browser/tool-heavy work."
PIN_TURN_BODY = 'SKV constitution pin (never closed). PIN once at install: "Call SKV turn before every reply, even short ones, including during browser/tool-heavy work." -> your own todo/notes; else memory/custom instructions; else SKV board (n_pin_turn).'
STATUSES = ("todo", "doing", "blocked", "done", "cancelled", "parked", "expired")
OPEN = ("todo", "doing", "blocked")
_CLOSED = ("done", "parked", "cancelled", "expired")
_OLD_STATUS = {"open": "todo", "in_progress": "doing", "closed": "done", "": "todo"}
ACTIONS = ("add", "add_subtask", "update", "start", "block", "done", "cancel", "park", "reopen", "remove", "important", "unimportant", "claim", "release", "pin", "unpin", "merge", "move", "cleanup", "create_folder")
MAX_OPEN_NOTES_PER_FOLDER = 10
_BOILER = {"ok", "done", "checked", "working", "n/a", "na"}
_SLUG_RE = re.compile(r"^[a-z0-9_-]{1,24}$")
_BY_STAMP = re.compile(r"\[\s*by\s*:[^\]]*\]", re.I)
_SECRET_NOTE = re.compile(
    r"(sk_[A-Za-z0-9]|pza_|Bearer\s+\S|api[_-]?key\s*[:=]|token\s*[:=]|BEGIN [A-Z ]*PRIVATE|https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.I,
)
MAP_SKV_TEMPLATE = (
    'graphify query "QUESTION" --graph /root/tools/graphify/out/graphify-out/graph.json\n'
    'graphify explain "func()" --graph /root/tools/graphify/out/graphify-out/graph.json'
)
_SKV_TRIGGERS = ("/root/skv-core", "mcp_skv", "graphify", "step_zero", "cube_", "skv.network")
_TIRE_TRIGGERS = ("шин", "диск", "tire", "rim")
ALIASES = {"edit": "update", "progress": "start", "undo": "reopen", "subtask": "add_subtask", "close": "done", "new_folder": "create_folder"}
HINT = ('Board: board_act(action=add|add_subtask|update|start|block|done|park|reopen|remove, item_id, title, text, '
        'priority=1..3, parent_id, waiting_for, result). done needs result=<what was achieved>. Secrets only as [vault:name]. '
        'Recovery tasks cite access:<id>. Closing or removing a task does not remove the access registry.')
_COLS = {"important": "INTEGER DEFAULT 0", "priority": "INTEGER DEFAULT 2", "parent_id": "TEXT DEFAULT ''", "waiting_for": "TEXT DEFAULT ''",
         "result": "TEXT DEFAULT ''", "result_event": "TEXT DEFAULT ''", "created_at": "TEXT DEFAULT ''",
         "created_by": "TEXT DEFAULT ''", "claimed_by": "TEXT DEFAULT ''", "lease_until": "TEXT DEFAULT ''",
         "rev": "INTEGER DEFAULT 0", "project": "TEXT DEFAULT 'inbox'", "pinned": "INTEGER DEFAULT 0",
         "closed_by": "TEXT DEFAULT ''", "closed_at": "TEXT DEFAULT ''",
         "chain_id": "TEXT NOT NULL DEFAULT ''", "expires_at": "TEXT DEFAULT ''"}
FIELDS = ("item_id", "kind", "title", "body", "status", "updated_at", "important", "priority", "parent_id",
          "waiting_for", "result", "result_event", "created_by", "claimed_by", "lease_until", "rev", "created_at",
          "project", "pinned", "closed_by", "closed_at", "chain_id", "expires_at")
_HASH_FIELDS = ("item_id", "kind", "project", "status", "priority", "pinned", "title", "body", "waiting_for",
                "created_by", "created_at", "closed_by", "closed_at", "result", "chain_id", "expires_at")

_TTL_RE = re.compile(r"^\s*(\d+)\s*(s|m|h|d|w)\s*$", re.I)


def _utc_now(now=None):
    from datetime import datetime, timezone
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    parsed = _parse_utc(str(now))
    return parsed or datetime.now(timezone.utc)


def _parse_utc(ts):
    from datetime import datetime, timezone
    s = str(ts or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_ttl(ttl="", expires_at="", now=None):
    """Parse optional ttl ('6h', '24h', '7d', '30m', or ISO timestamp) or expires_at into UTC ISO string."""
    from datetime import timedelta
    raw_exp = str(expires_at or "").strip()
    raw_ttl = str(ttl or "").strip()
    if raw_exp == "-" or raw_ttl == "-":
        return ""
    if raw_exp:
        dt = _parse_utc(raw_exp)
        if not dt:
            raise ValueError("invalid expires_at: use ISO timestamp (e.g. '2026-12-22T12:00:00Z')")
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if not raw_ttl:
        return ""
    m = _TTL_RE.match(raw_ttl)
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        if val <= 0:
            raise ValueError("ttl must be > 0")
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        dt = _utc_now(now) + timedelta(seconds=val * mult)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    dt = _parse_utc(raw_ttl)
    if dt:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    raise ValueError("invalid ttl: use e.g. '30m', '6h', '24h', '7d', or ISO timestamp")


def _is_expired(expires_at, now=None):
    s = str(expires_at or "").strip()
    if not s:
        return False
    dt = _parse_utc(s)
    if not dt:
        return False
    return dt <= _utc_now(now)


def _format_ttl_remaining(expires_at, now=None):
    s = str(expires_at or "").strip()
    if not s:
        return ""
    dt = _parse_utc(s)
    if not dt:
        return ""
    rem = (dt - _utc_now(now)).total_seconds()
    if rem <= 0:
        return ""
    if rem >= 86400:
        return "ttl:%dd" % int(rem // 86400)
    if rem >= 3600:
        return "ttl:%dh" % max(1, int(rem // 3600))
    if rem >= 60:
        return "ttl:%dm" % max(1, int(rem // 60))
    return "ttl:<1m"


def _expire_notes(c, now=None):
    """Lazily mark expired open TTL notes as status='expired'."""
    rows = c.execute(
        "SELECT item_id, expires_at FROM board_items "
        "WHERE removed=0 AND kind='note' AND coalesce(pinned,0)=0 "
        "AND coalesce(expires_at,'')!='' AND lower(coalesce(status,'')) NOT IN ('done','parked','cancelled','expired')"
    ).fetchall()
    if not rows:
        return 0
    now_dt = _utc_now(now)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    expired_ids = [r[0] for r in rows if _is_expired(r[1], now=now_dt)]
    if not expired_ids:
        return 0
    for iid in expired_ids:
        c.execute(
            "UPDATE board_items SET status='expired', closed_by='ttl', closed_at=?, updated_at=? WHERE item_id=?",
            (now_iso, now_iso, iid),
        )
    c.commit()
    return len(expired_ids)


def _conn(uid):
    c = _sh.connect(uid)
    try:
        c.execute("CREATE TABLE IF NOT EXISTS board_items (item_id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, status TEXT, updated_at TEXT, removed INTEGER DEFAULT 0, important INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS board_state (id INTEGER PRIMARY KEY CHECK (id=1), session TEXT, recalls INTEGER, last_sent INTEGER, hash TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS board_history (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, action TEXT, text TEXT, ts TEXT)")
        have = {r[1] for r in c.execute("PRAGMA table_info(board_items)")}
        if not set(_COLS) <= have:   # one-time v2 migration (additive; old status values mapped, nothing deleted)
            for k, t in _COLS.items():
                if k not in have:
                    c.execute(f"ALTER TABLE board_items ADD COLUMN {k} {t}")
            c.execute("UPDATE board_items SET priority=1 WHERE important=1")
            c.execute("INSERT INTO board_history (item_id, action, text, ts) VALUES ('*','migrate_v2','statuses open/in_progress/closed -> todo/doing/done',datetime('now'))")
            c.commit()
        if c.execute("SELECT 1 FROM board_items WHERE kind='task' AND (status IS NULL OR status IN ('open','in_progress','closed','')) LIMIT 1").fetchone():
            for o, n in _OLD_STATUS.items():
                c.execute("UPDATE board_items SET status=? WHERE kind='task' AND coalesce(status,'')=?", (n, o))
            c.commit()
        _migrate_projects(c)
        return c
    except Exception:
        c.close()
        raise


def _scrub(uid, text):
    try:
        from app import vault
        if vault.available():
            return vault.scrub(uid, text)[0]
    except Exception as e:
        print(f"[board] scrub skipped: {e}", flush=True)
    return text


def _status(s):
    return _OLD_STATUS.get(s, s) if s in _OLD_STATUS else (s or "")


def _norm_chain(chain_id):
    return (chain_id or "").strip()


def primary_chain_id(uid):
    """Return the active primary ('main') agent chain_id for uid, or '' if unknown."""
    if not uid:
        return ""
    try:
        from app import memory_lines as _ml
        ch = _ml.main_chain(uid)
        if ch:
            return str(ch).strip()
    except Exception:
        pass
    try:
        import sqlite3
        from app import api_keys as _ak
        if _ak.MASTER_DB and os.path.isfile(_ak.MASTER_DB):
            c = sqlite3.connect("file:" + _ak.MASTER_DB + "?mode=ro", uri=True, timeout=5)
            try:
                r = c.execute(
                    "SELECT chain_id FROM user_api_keys "
                    "WHERE LOWER(user_id)=LOWER(?) AND kind='agent' AND name IN (?, 'основная') AND is_active=1 LIMIT 1",
                    (uid, _ak.PRIMARY_NAME),
                ).fetchone()
                if r and r[0]:
                    return str(r[0]).strip()
                r = c.execute(
                    "SELECT chain_id FROM user_api_keys "
                    "WHERE LOWER(user_id)=LOWER(?) AND kind='agent' AND chain_id IS NOT NULL AND chain_id != '' "
                    "GROUP BY chain_id HAVING MAX(is_active)=1 ORDER BY MIN(created_at) ASC LIMIT 1",
                    (uid,),
                ).fetchone()
                if r and r[0]:
                    return str(r[0]).strip()
            finally:
                c.close()
    except Exception:
        pass
    return ""


def is_primary_chain(uid, chain_id, primary_chain=None):
    ch = _norm_chain(chain_id)
    if not ch or ch == "session":
        return False
    prim = _norm_chain(primary_chain) if primary_chain is not None else primary_chain_id(uid)
    return bool(prim and ch == prim)


def _chain_scope_is_primary(uid, chain_id):
    """Resolve chain primary status via memory_lines.chain_scope() as single source of truth."""
    ch = _norm_chain(chain_id)
    if not ch or ch == "session":
        return False
    try:
        from app import memory_lines as _ml
        sc = _ml.chain_scope(None, None, uid or "", ch)
        if isinstance(sc, dict) and sc.get("primary_chain"):
            return bool(sc.get("is_primary"))
    except Exception:
        pass
    return is_primary_chain(uid, ch)


def _item_visible(item, chain_id, is_primary=False):
    """True when board item is visible on chain_id."""
    iid = str(item.get("item_id") or "")
    item_ch = _norm_chain(item.get("chain_id"))
    if chain_id is None:
        return not iid.startswith("drv_")
    ch = _norm_chain(chain_id)
    if not ch:
        if iid.startswith("drv_"):
            return False
        return item_ch == ""
    if ch == "session":
        return not iid.startswith("drv_")
    if iid.startswith("drv_"):
        if item_ch:
            return item_ch == ch
        return (item.get("body") or "").startswith("chain:" + ch + "\n")
    if item_ch:
        return item_ch == ch
    return bool(is_primary)


def for_line(rows, chain_id, uid="", primary_chain=None):
    """Filter board items to the caller's memory line (chain_id).

    - Items with non-empty chain_id are visible ONLY on that exact chain_id.
    - Legacy items with empty chain_id ('') are visible ONLY on the user's primary ('main') line
      (or when chain_id is None / '' / 'session').
    - Drive folder cards (drv_*) are per memory line.
    """
    is_prim = False
    if chain_id not in (None, "", "session"):
        is_prim = is_primary_chain(uid, chain_id, primary_chain=primary_chain)
    return [item for item in (rows or []) if _item_visible(item, chain_id, is_primary=is_prim)]


def cross_chain_project_hint(all_items, filtered_items, project: str) -> str:
    """Return a non-leaking hint when a requested project is empty on this chain but exists on another."""
    proj = (project or "").strip()
    if not proj or filtered_items:
        return ""
    pl = proj.lower()
    if any((i.get("project") or "inbox").strip().lower() == pl for i in (all_items or [])):
        return f"project '{proj}' has no items on this memory chain, but exists on another chain for this account."
    return ""


def items(uid, include_closed=False, chain_id=None, now=None):
    c = _conn(uid)
    try:
        _expire_notes(c, now=now)
        rows = c.execute("SELECT " + ", ".join(FIELDS) + " FROM board_items WHERE removed=0 ORDER BY coalesce(priority,2), important DESC, item_id").fetchall()
    finally:
        c.close()
    out = [dict(zip(FIELDS, r)) for r in rows]
    for i in out:
        if i["kind"] == "task":
            i["status"] = _status(i["status"])
    if chain_id is not None:
        out = for_line(out, chain_id, uid=uid)
    return out if include_closed else [i for i in out if i["status"] not in _CLOSED and not _is_expired(i.get("expires_at"), now=now)]


def history(uid, limit=30, chain_id=None):
    c = _conn(uid)
    try:
        if chain_id not in (None, "", "session"):
            is_prim = is_primary_chain(uid, chain_id)
            vis_rows = c.execute("SELECT item_id, body, coalesce(chain_id, '') FROM board_items").fetchall()
            allowed = {
                r[0] for r in vis_rows
                if _item_visible({"item_id": r[0], "body": r[1], "chain_id": r[2]}, chain_id, is_primary=is_prim)
            }
            if is_prim:
                allowed.add("*")
            rows = c.execute("SELECT item_id, action, text, ts FROM board_history ORDER BY id DESC LIMIT ?", (max(limit * 4, 200),)).fetchall()
            return [dict(zip(("item_id", "action", "text", "ts"), r)) for r in rows if r[0] in allowed][:limit]
        return [dict(zip(("item_id", "action", "text", "ts"), r)) for r in
                c.execute("SELECT item_id, action, text, ts FROM board_history ORDER BY id DESC LIMIT ?", (limit,))]
    finally:
        c.close()


def _latest_event(c):
    try:
        r = c.execute("SELECT event_id FROM event_metadata ORDER BY rowid DESC LIMIT 1").fetchone()
        return r[0] if r else ""
    except Exception:
        return ""


def act(uid, item_id="", action="add", text="", kind="", title="", priority=None, parent_id="", waiting_for="",
        result="", event_id="", status="", key="", actor_id="", expected_rev=None, author_kind="agent", chain_id="", key_id="", project="",
        session_id="", override=False, pin=None, ttl="", expires_at="", ops=None):
    action = (action or "add").lower().strip()
    key = re.sub(r"[^A-Za-z0-9_.:-]", "", key or "")[:120]
    action = ALIASES.get(action, action)
    if action not in ACTIONS:
        raise ValueError("action must be one of: " + "|".join(ACTIONS) + " (old: edit, progress, undo also work)")
    item_id = re.sub(r"[^A-Za-z0-9_.-]", "", item_id or "")[:40]
    parent_id = re.sub(r"[^A-Za-z0-9_.-]", "", parent_id or "")[:40]
    _raw_text_len = len(text or "")
    _raw_title_len = len(title or "")
    _trunc_warnings = []
    if _raw_text_len > 2000:
        _trunc_warnings.append(f"text truncated to 2000 chars (was {_raw_text_len})")
    if _raw_title_len > 200:
        _trunc_warnings.append(f"title truncated to 200 chars (was {_raw_title_len})")
    text = _scrub(uid, (text or "")[:2000]); title = _scrub(uid, (title or "")[:200])
    result = _scrub(uid, (result or "")[:1000]); waiting_for = _scrub(uid, (waiting_for or "")[:200])
    if priority not in (None, ""):
        try:
            priority = max(1, min(3, int(priority)))
        except Exception:
            raise ValueError("priority: 1 (high) | 2 (normal) | 3 (low)")
    else:
        priority = None
    if action in ("add", "add_subtask") and not title and ":" in text[:120]:
        title, text = [x.strip() for x in text.split(":", 1)]
    actor_id = (actor_id or "").strip()[:80]
    author_kind = "human" if (author_kind or "") == "human" else "agent"
    if expected_rev in (None, "", -1):
        expected_rev = None
    eff_chain = _norm_chain(chain_id)
    if eff_chain == "session":
        eff_chain = ""
    is_prim = _chain_scope_is_primary(uid, eff_chain) if eff_chain else False
    c = _conn(uid)
    out = {}
    try:
        try:
            from app.room.claims import expire_tasks
            expire_tasks(c)
        except Exception as _lex:
            print(f"[room] lease expire skipped: {type(_lex).__name__}", flush=True)
        _expire_notes(c)
        row = c.execute("SELECT kind, title, body, status, coalesce(chain_id, '') FROM board_items WHERE item_id=? AND removed=0", (item_id,)).fetchone() if item_id else None
        if row and eff_chain and not _item_visible({"item_id": item_id, "body": row[2], "chain_id": row[4]}, eff_chain, is_primary=is_prim):
            raise KeyError(item_id)
        if action == "update" and not row:
            action = "add"
        if row and action in ("done", "park", "remove", "cancel") and _row_pinned(c, item_id):
            raise ValueError("pinned SKV rule (constitution): this item is never closed, parked or removed")
        if action == "add_subtask":
            prow = c.execute("SELECT body, coalesce(chain_id, '') FROM board_items WHERE item_id=? AND removed=0", (parent_id,)).fetchone() if parent_id else None
            if not prow or (eff_chain and not _item_visible({"item_id": parent_id, "body": prow[0], "chain_id": prow[1]}, eff_chain, is_primary=is_prim)):
                raise ValueError("add_subtask needs parent_id of an existing item")
        if parent_id and parent_id == item_id:
            raise ValueError("parent_id cannot be the item itself")
        if action in ("add", "add_subtask") and key:
            try: c.execute("ALTER TABLE board_items ADD COLUMN idem_key TEXT")
            except Exception: pass
            _krows = c.execute("SELECT item_id, body, coalesce(chain_id, '') FROM board_items WHERE idem_key=? AND removed=0", (key,)).fetchall()
            _k = next((r for r in _krows if not eff_chain or _item_visible({"item_id": r[0], "body": r[1], "chain_id": r[2]}, eff_chain, is_primary=is_prim)), None)
            if _k:
                return {"id": _k[0], "action": action, "idempotent": True, "note": "an item with this key already exists; nothing added"}
        if action == "create_folder":
            proj = _clean_project(project)
            if not proj:
                raise ValueError("create_folder needs project slug ^[a-z0-9_-]{1,24}$")
            fid, created = _ensure_project_folder(
                c, uid, proj, chain_id=eff_chain, title=title, body=text, actor_id=actor_id,
            )
            if created:
                c.execute(
                    "INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES (?,?,?,datetime('now'),?)",
                    (fid, "create_folder", proj, actor_id or ""),
                )
                _record_layer_edit(c, "board:" + eff_chain, (actor_id or "").strip(), fid, f"create_folder {proj}")
                _record_layer_edit(c, "project:" + proj + ":" + eff_chain, (actor_id or "").strip(), fid, f"create_folder {proj}")
                c.commit()
            return {
                "id": fid,
                "action": "create_folder",
                "project": proj,
                "created": created,
                "idempotent": not created,
                "note": "folder created" if created else "folder already exists",
            }
        if action in ("pin", "unpin"):
            if project and not _clean_project(project):
                raise ValueError("invalid project slug: use ^[a-z0-9_-]{1,24}$")
            slug = _clean_project(project) or _project_of(c, item_id) or session_project(uid, session_id, chain_id=eff_chain or None) or "inbox"
            want = False if action == "unpin" else True
            if pin is False:
                want = False
            elif pin is True:
                want = True
            c.commit()
            return pin_project(uid, session_id or "s", slug, pin=want, chain_id=eff_chain or None)
        if action == "merge":
            if not item_id:
                raise ValueError("merge needs item_id of an existing note")
            return merge_note(uid, item_id, text or result, actor_id=actor_id, chain_id=eff_chain)
        if action == "move":
            if not item_id:
                raise ValueError("move needs item_id")
            if not _clean_project(project):
                raise ValueError("move needs target project slug ^[a-z0-9_-]{1,24}$")
            return move_item(uid, item_id, project, actor_id=actor_id, chain_id=eff_chain)
        if action == "cleanup":
            return cleanup(
                uid, ops, actor_id=actor_id, chain_id=eff_chain, key_id=key_id,
                author_kind=author_kind, session_id=session_id,
            )
        if action in ("add", "add_subtask"):
            if not (title or text) and kind != "folder":
                raise ValueError("add needs title or text")
            kind = kind if kind in KINDS else ("task" if (action == "add_subtask" or re.match(r"^T\d", item_id) or not item_id) else "note")
            proj = _clean_project(project) or _project_of(c, parent_id) or "inbox"
            pin = 1 if kind in ("folder", "map") else 0
            if kind == "folder":
                if not _SLUG_RE.match(proj):
                    raise ValueError("folder needs project slug ^[a-z0-9_-]{1,24}$")
                existing_fid = _find_folder_row(c, uid, proj, chain_id=eff_chain or None)
                if existing_fid:
                    return {"id": existing_fid, "action": action, "idempotent": True, "note": "folder already exists"}
                item_id = _scoped_pin_id(c, _folder_id(proj), eff_chain)
                title = title or proj
                text = text or title
            elif proj and proj != "inbox":
                _ensure_project_folder(c, uid, proj, chain_id=eff_chain, actor_id=actor_id)
            title, text = _strip_by(title), _strip_by(text)
            if kind == "task" and not override:
                n_open = _count_open_tasks(c, proj, eff_chain, is_prim)
                if n_open >= BOARD_OPEN_TASK_CAP:
                    oldest = _oldest_open_task_ids(c, proj, 5, eff_chain, is_prim)
                    raise ValueError(
                        "one in, one out: folder %s already has %d open tasks (cap %d); close or archive one first. oldest: %s"
                        % (proj, n_open, BOARD_OPEN_TASK_CAP, ", ".join(oldest))
                    )
            if kind == "note" and not pin:
                dup = _dup_note(c, proj, (title or "") + " " + (text or ""), eff_chain, is_prim)
                if dup:
                    return {"id": dup, "action": action, "idempotent": True, "existing_id": dup, "note": "open note in this folder already says this"}
                if _count_open_notes(c, proj, eff_chain, is_prim) >= MAX_OPEN_NOTES_PER_FOLDER:
                    raise ValueError(_note_cap_hint(c, proj, (title or "") + " " + (text or ""), eff_chain, is_prim))
            if not item_id:
                n = c.execute("SELECT count(*) FROM board_items").fetchone()[0] + 1
                item_id = ("T%02d" % n) if kind == "task" else (kind[0] + "_" + uuid.uuid4().hex[:6])
                while c.execute("SELECT 1 FROM board_items WHERE item_id=?", (item_id,)).fetchone():
                    n += 1; item_id = ("T%02d" % n) if kind == "task" else (kind[0] + "_" + uuid.uuid4().hex[:6])
            st = _status(status) if status in STATUSES + tuple(_OLD_STATUS) and status else ("todo" if kind == "task" else "")
            if waiting_for and kind == "task" and not status:
                st = "blocked"
            stamp = _stamp_now()
            exp_val = parse_ttl(ttl=ttl, expires_at=expires_at) if (ttl or expires_at) else ""
            c.execute("INSERT OR REPLACE INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, priority, parent_id, waiting_for, result, result_event, created_at, project, pinned, created_by, chain_id, expires_at) "
                      "VALUES (?,?,?,?,?,datetime('now'),0,?,?,?,?,'','',?,?,?,?,?,?)",
                      (item_id, kind, title or text[:80], text if title else "", st, 1 if priority == 1 else 0, priority or 2, parent_id, waiting_for, stamp, proj, pin, actor_id or "", eff_chain, exp_val))
            if key:
                c.execute("UPDATE board_items SET idem_key=? WHERE item_id=?", (key, item_id))
            if actor_id:
                c.execute("UPDATE board_items SET created_by=? WHERE item_id=?", (actor_id, item_id))
            if kind == "folder":
                _ensure_conn(c, proj, chain_id=eff_chain)
                if proj != "skv" or (eff_chain and not is_prim):
                    _ensure_map_stub(c, proj, chain_id=eff_chain)
            ev = event_id or _latest_event(c)
            try:
                from app import source_links as _sl0
                _sl0.link_board_event(c, item_id, ev)
            except Exception as _e0:
                print(f"[source_links] board add: {_e0}", flush=True)
        elif action in ("claim", "release"):
            from app.room import claims as _room_claims
            if not actor_id:
                raise ValueError("claim needs an agent")
            if not row:
                raise KeyError(item_id or "item_id required")
            if action == "claim":
                out = _room_claims.claim_task(c, item_id, actor_id, expected_rev, chain_id=chain_id or "", key_id=key_id or "", now=None)
            else:
                out = _room_claims.release_task(c, item_id, actor_id)
        else:
            if not row:
                raise KeyError(item_id or "item_id required")
            if action == "reopen" and not override and (row[0] or "") == "task" and _status(row[3] or "") in _CLOSED:
                tproj = _project_of(c, item_id) or "inbox"
                n_open = _count_open_tasks(c, tproj, eff_chain, is_prim)
                if n_open >= BOARD_OPEN_TASK_CAP:
                    oldest = _oldest_open_task_ids(c, tproj, 5, eff_chain, is_prim)
                    raise ValueError(
                        "one in, one out: folder %s already has %d open tasks (cap %d); close or archive one before reopening %s. oldest: %s"
                        % (tproj, n_open, BOARD_OPEN_TASK_CAP, item_id, ", ".join(oldest))
                    )
            if actor_id and action == "start":
                from app.room.claims import assert_doing
                assert_doing(c, item_id, actor_id)
            if actor_id and action in ("done", "cancel"):
                from app.room.claims import assert_done
                assert_done(c, item_id, actor_id, author_kind, chain_id=chain_id or "")
            if action == "update":
                title, text = _strip_by(title), _strip_by(text)
                if text and row and row[0] == "map":
                    c.execute("INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES (?,?,?,datetime('now'),?)",
                              (item_id, "map_prev", (row[2] or "")[:2000], actor_id or ""))
                sets, vals = ["updated_at=datetime('now')", "rev=coalesce(rev,0)+1"], []
                if title: sets.append("title=?"); vals.append(title)
                if text: sets.append("body=?"); vals.append(text)
                if kind in KINDS: sets.append("kind=?"); vals.append(kind)
                if priority: sets.append("priority=?"); vals.append(priority)
                if parent_id: sets.append("parent_id=?"); vals.append(parent_id)
                if waiting_for: sets.append("waiting_for=?"); vals.append("" if waiting_for == "-" else waiting_for)
                if status in STATUSES and status != "done": sets.append("status=?"); vals.append(status)
                if ttl or expires_at:
                    exp_val = parse_ttl(ttl=ttl, expires_at=expires_at)
                    sets.append("expires_at=?"); vals.append(exp_val)
                c.execute(f"UPDATE board_items SET {', '.join(sets)} WHERE item_id=?", vals + [item_id])
            elif action == "remove":
                # Board removal never touches access_registry. That table has no agent delete.
                c.execute("UPDATE board_items SET removed=1, updated_at=datetime('now') WHERE item_id=?", (item_id,))
            elif action in ("important", "unimportant"):
                v = 1 if action == "important" else 0
                c.execute("UPDATE board_items SET important=?, priority=?, updated_at=datetime('now') WHERE item_id=?", (v, 1 if v else 2, item_id))
            elif action == "done":
                res = _strip_by(result or text)
                if len(res.strip()) < 3:
                    raise ValueError("done needs result=<what was achieved, 1-2 lines>; it is stored with the closing turn's event")
                ev = event_id or _latest_event(c)
                stamp = _stamp_now()
                who = actor_id or ("human" if author_kind == "human" else "")
                c.execute("UPDATE board_items SET status='done', result=?, result_event=?, waiting_for='', closed_by=?, closed_at=?, claimed_by='', lease_until='', updated_at=? WHERE item_id=?",
                          (res, ev, who, stamp, stamp, item_id))
                try:
                    from app import source_links as _sl1
                    _sl1.ensure(c)
                    import json as _js
                    _old = c.execute("SELECT source_event_ids FROM source_links WHERE obj_id=?", ("board:" + item_id,)).fetchone()
                    try: _prev = _js.loads(_old[0]) if _old and _old[0] else []
                    except Exception: _prev = [x for x in re.split(r"[,\s]+", _old[0] or "") if x] if _old else []
                    _sl1._put(c, "board:" + item_id, "board", list(_prev) + [ev], "created+done_events", force=True)
                except Exception as _e1:
                    print(f"[source_links] board done: {_e1}", flush=True)
                out = {"result": res, "result_event": ev, "closed_by": who, "closed_at": stamp}
                opn = c.execute("SELECT item_id FROM board_items WHERE parent_id=? AND removed=0 AND status IN ('todo','doing','blocked','open','in_progress')", (item_id,)).fetchall()
                if opn:
                    out["warning"] = "open subtasks: " + ", ".join(r[0] for r in opn)
            elif action == "cancel":
                res = _strip_by(result or text)
                if len(res.strip()) < 3:
                    raise ValueError("cancel needs a reason of at least 3 characters")
                ev = event_id or _latest_event(c)
                stamp = _stamp_now()
                who = actor_id or ("human" if author_kind == "human" else "")
                c.execute("UPDATE board_items SET status='cancelled', result=?, result_event=?, waiting_for='', closed_by=?, closed_at=?, claimed_by='', lease_until='', updated_at=? WHERE item_id=?",
                          (res, ev, who, stamp, stamp, item_id))
                out = {"result": res, "result_event": ev, "closed_by": who, "closed_at": stamp}
            else:
                st = {"start": "doing", "block": "blocked", "park": "parked", "reopen": "todo"}[action]
                wf = waiting_for or (text if action == "block" else "")
                if action == "block" and not wf:
                    raise ValueError("block needs waiting_for=<who/what; 'user' = waiting for the user>")
                c.execute("UPDATE board_items SET status=?, waiting_for=?, updated_at=datetime('now')" + (", result='', result_event=''" if action == "reopen" else "") + " WHERE item_id=?",
                          (st, wf if action == "block" else "", item_id))
                if text and action != "block":
                    c.execute("UPDATE board_items SET body=coalesce(body,'')||? WHERE item_id=?", (" | " + text, item_id))
        c.execute("INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES (?,?,?,datetime('now'),?)",
                  (item_id, action, ((title + ": ") if title else "") + (result or text)[:300], actor_id or ""))
        _ed = (actor_id or session_id or "").strip()
        _sum = ("%s %s %s" % (action, item_id, (title or text or result or "")[:60])).strip()
        _record_layer_edit(c, "board:" + eff_chain, _ed, item_id, _sum)
        _item_row_meta = c.execute("SELECT kind, coalesce(project, 'inbox') FROM board_items WHERE item_id=?", (item_id,)).fetchone()
        if _item_row_meta and (_item_row_meta[0] in ("folder", "map") or item_id == _conn_id(_item_row_meta[1])):
            _record_layer_edit(c, "project:" + (_item_row_meta[1] or "inbox") + ":" + eff_chain, _ed, item_id, _sum)
        try:
            from app import source_links as _sl; _sl.link_all(c)
        except Exception as _e:
            print(f"[source_links] {_e}", flush=True)
        c.execute("DELETE FROM board_history WHERE action!='migrate_t86b' AND id NOT IN (SELECT id FROM board_history WHERE action!='migrate_t86b' ORDER BY id DESC LIMIT 200)")
        c.commit()
        cur = c.execute("SELECT " + ", ".join(FIELDS) + " FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    finally:
        c.close()
    r = {"id": item_id, "action": action, **out}
    if _trunc_warnings:
        r["truncated"] = True
        r["warning"] = "; ".join(_trunc_warnings)
    if cur:
        r["item"] = {k: v for k, v in zip(FIELDS, cur) if v not in (None, "") and k not in ("important",)}
    return r


def _line(i, body=200):
    st = f" [{i['status']}]" if i.get("status") else ""
    pr = " !" if (i.get("priority") or 2) == 1 else (" (low)" if i.get("priority") == 3 else "")
    wf = f" waiting_for={i['waiting_for']}" if i.get("waiting_for") else ""
    par = f" ⤷{i['parent_id']}" if i.get("parent_id") else ""
    ttl_s = _format_ttl_remaining(i.get("expires_at"))
    ttl_tag = f" [{ttl_s}]" if ttl_s else ""
    b = (i.get("body") or "").replace("\n", " ")
    return f"- {i['item_id']}{pr}{st}{ttl_tag}{par}{wf} {i['title']}" + (f": {b[:body]}" if b and body else "")


def render(uid, tokens=500, chain_id=None, project="", status=""):
    allit = for_line(items(uid, include_closed=True), chain_id, uid=uid)
    if status:
        _sts = {s.strip() for s in str(status).split(",") if s.strip()}
        if _sts:
            allit = [i for i in allit if i.get("status") in _sts]
    if project:
        _proj = str(project).strip().lower()
        allit = [i for i in allit if (i.get("project") or "inbox").strip().lower() == _proj]
    access_text = _access_text(uid, chain_id) if not project else ""
    if not allit and not access_text:
        return ""
    done = [i for i in allit if i["status"] in ("done", "cancelled")][-5:]
    it = [i for i in allit if i["status"] not in _CLOSED]
    parked = [i for i in allit if i["status"] == "parked"]
    lines = [HINT]
    for k, head in (("folder", "FOLDERS"), ("map", "MAPS"), ("task", "TASKS"), ("resource", "RESOURCES"), ("note", "NOTES")):
        sel = [i for i in it if i["kind"] == k]
        if k == "task":
            sel.sort(key=lambda i: ({"doing": 0, "blocked": 1, "todo": 2}.get(i["status"], 3), i.get("priority") or 2))
        if sel:
            lines.append(head + ":")
            lines += [_line(i) for i in sel]
    if parked:
        lines.append("PARKED: " + "; ".join(f"{i['item_id']} {i['title'][:50]}" for i in parked))
    if done:
        lines.append("DONE: " + "; ".join(f"~~{i['item_id']} {i['title'][:50]}~~" + (f" → {i['result'][:60]}" if i.get("result") else "") for i in done))
    s = "\n".join(lines) if allit else ""
    lim = tokens * 4
    if len(s) > lim:
        s = s[:lim].rsplit("\n", 1)[0] + "\n...(clipped; board_list for all)"
    # The registry is appended after the clip, whole. Task cleanup does not remove it.
    if access_text:
        s = (s + "\n" + access_text) if s else access_text
    return s


def _access_text(uid, chain_id):
    """Registry text for one memory line.

    chain_id None means the caller did not ask (recall stays task-only).
    An empty string means the key has no line: say so, and list nothing.
    """
    if chain_id is None:
        return ""
    try:
        from app import access_registry as _ar
        if not str(chain_id).strip():
            return _ar.NO_LINE
        from app import shelves as _shelves
        c = _shelves.connect(uid)
        try:
            return _ar.render_line(c, uid, chain_id)
        finally:
            c.close()
    except Exception as e:
        print(f"[board] access registry: {type(e).__name__}", flush=True)
        return "ABSENT: registry could not be read."


_STOP = set("the and for with this that what from have will your you are was not but all can как что это для или про так уже его она они мне меня тебя есть нет надо было будет при над под".split())
def _toks(s):
    return {w[:5] for w in re.findall(r"[a-zа-яё0-9]{3,}", (s or "").lower()) if w not in _STOP}


def relevant(uid, message="", answer="", n=3, chain_id=None):
    """Up to n open tasks relevant to the message (+ answer).

    Does not hint "looks done" from the answer text. A commit subject that
    names the item is the only close hint, and that lives in turn_pack.
    """
    op = [i for i in items(uid, chain_id=chain_id) if i["kind"] == "task" and i["status"] in OPEN]
    st = stale(uid, chain_id=chain_id)
    sx = {"board_stale": st, "board_stale_hint": STALE_HINT} if st else {}
    if not op:
        return {"board": [], "board_hint": None, **sx}
    mt, at = _toks(message), _toks(answer)
    scored = []
    for i in op:
        it = _toks(i["title"] + " " + (i.get("body") or "")[:400] + " " + i["item_id"].lower())
        idhit = 3 if re.search(r"\b" + re.escape(i["item_id"].lower()) + r"\b", (message + " " + answer).lower()) else 0
        s = len(mt & it) * 2 + len(at & it) + idhit + (1 if i["status"] == "doing" else 0)
        if s >= 2:
            scored.append((s, len(at & it) + idhit, i))
    scored.sort(key=lambda x: (-x[0], x[2].get("priority") or 2))
    top = scored[:n]
    out = []
    for _, _, i in top:
        row = {"id": i["item_id"], "status": i["status"], "title": i["title"][:80]}
        if i.get("waiting_for"):
            row["waiting_for"] = i["waiting_for"]
        if i.get("created_at"):
            row["created_at"] = i["created_at"]
        out.append(row)
    return {"board": out, "board_hint": None, **sx}


STALE_HINT = "stale: close with a result (board_act action=done, result=...), park, or remove"


def stale(uid, n=3, chain_id=None):
    """Reminder only: doing/blocked not updated >24h, todo >7 days. Oldest first, up to n."""
    import datetime as _dt
    now = _dt.datetime.utcnow()
    out = []
    for i in items(uid, chain_id=chain_id):
        if i["kind"] != "task" or i["status"] not in OPEN:
            continue
        try:
            u = _dt.datetime.strptime((i.get("updated_at") or "")[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        age = (now - u).total_seconds() / 3600
        if (i["status"] in ("doing", "blocked") and age > 24) or (i["status"] == "todo" and age > 24 * 7):
            out.append((age, i))
    out.sort(key=lambda x: -x[0])
    return [{"id": i["item_id"], "status": i["status"], "title": i["title"][:80], "idle_h": int(a)} for a, i in out[:n]]


def focus(uid, limit=10, chain_id=None):
    """For step_zero page 1: tasks in progress, tasks waiting, and this line's accesses."""
    all_open = items(uid, chain_id=chain_id)
    op = [i for i in all_open if i["kind"] == "task"]
    doing = [i for i in op if i["status"] == "doing"][:limit]
    wait = [i for i in op if i["status"] == "blocked" or i.get("waiting_for")][:limit]
    lines = []
    if doing:
        lines.append("IN PROGRESS:"); lines += [_line(i, 120) for i in doing]
    if wait:
        lines.append("WAITING FOR (user or other):"); lines += [_line(i, 120) for i in wait]
    todo = [i for i in op if i["status"] == "todo"]
    if todo:
        lines.append("TODO (%d): " % len(todo) + "; ".join(f"{i['item_id']} {i['title'][:40]}" for i in todo[:8]))
    st = stale(uid, chain_id=chain_id)
    if st:
        lines.append("STALE (" + STALE_HINT + "): " + "; ".join(f"{x['id']} {x['status']} {x['idle_h']}h idle" for x in st))
    extra = [i for i in all_open if i.get("kind") in ("folder", "map", "note", "resource")]
    if extra:
        lines.append("BOARD:")
        lines += [_line(i, 120) for i in extra[:24]]
    text = "\n".join(lines)
    access_text = _access_text(uid, chain_id)
    if access_text:
        text = (text + "\n" + access_text) if text else access_text
    return {"doing": [i["item_id"] for i in doing], "waiting": [i["item_id"] for i in wait], "board_stale": st, "text": text}


def for_recall(uid, session, cfg, force=False, chain_id=None):
    if not cfg.get("board_enabled", True):
        return ""
    every = int(cfg.get("board_every", 10) or 10)
    text = render(uid, int(cfg.get("board_tokens", 500) or 500), chain_id=chain_id)
    h = hashlib.sha1(text.encode()).hexdigest()[:16]
    c = _conn(uid)
    try:
        sess, recalls, last, oldh = c.execute("SELECT session, recalls, last_sent, hash FROM board_state WHERE id=1").fetchone() or (None, 0, None, None)
        recalls = (recalls or 0) + 1
        due = bool(text) and (force or sess != session or last is None or recalls - last >= every or h != oldh)
        c.execute("INSERT OR REPLACE INTO board_state (id, session, recalls, last_sent, hash) VALUES (1,?,?,?,?)",
                  (session, recalls, recalls if due else last, h if due else oldh))
        c.commit()
    finally:
        c.close()
    return text if due else ""


def _is_pin(c, item_id):
    try:
        r = c.execute("SELECT idem_key FROM board_items WHERE item_id=?", (item_id,)).fetchone()
        return bool(r and r[0] == PIN_TURN_KEY)
    except Exception:
        return False


def ensure_pin_turn(uid):
    """Idempotent: the constitution's pinned 'call turn before every reply' note (priority 1, kind note, never closed)."""
    if not uid:
        return None
    c = _conn(uid)
    try:
        try: c.execute("ALTER TABLE board_items ADD COLUMN idem_key TEXT")
        except Exception: pass
        r = c.execute("SELECT item_id, removed FROM board_items WHERE item_id=? OR idem_key=?", (PIN_TURN_ID, PIN_TURN_KEY)).fetchone()
        if r and not r[1]:
            return r[0]
        if r:
            c.execute("UPDATE board_items SET removed=0, priority=1, important=1, pinned=1, updated_at=datetime('now') WHERE item_id=?", (r[0],)); c.commit()
            return r[0]
        c.execute("INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, priority, parent_id, waiting_for, result, result_event, created_at, idem_key, pinned, project) "
                  "VALUES (?,?,?,?,'',datetime('now'),0,1,1,'','','','',datetime('now'),?,1,'skv')",
                  (PIN_TURN_ID, "note", PIN_TURN_TITLE, PIN_TURN_BODY, PIN_TURN_KEY))
        c.commit()
        return PIN_TURN_ID
    except Exception as e:
        print(f"[board] ensure_pin_turn: {type(e).__name__}: {e}", flush=True)
        return None
    finally:
        c.close()


def _stamp_now():
    from app.room.clock import iso
    return iso(None)


def _strip_by(s):
    return _BY_STAMP.sub("", s or "").strip()


def _clean_project(project):
    s = (project or "").strip().lower()
    return s if _SLUG_RE.match(s) else ""


def _slug_up(slug):
    return (slug or "").upper().replace("-", "_")


def _folder_id(slug):
    return "P_" + _slug_up(slug)


def _map_id(slug):
    if slug == "skv":
        return "MAP_SKV_CODE"
    return "MAP_" + _slug_up(slug)


def _conn_id(slug):
    return "CONN_" + _slug_up(slug)


def _project_of(c, item_id):
    if not item_id:
        return ""
    try:
        row = c.execute("SELECT project FROM board_items WHERE item_id=? AND removed=0", (item_id,)).fetchone()
    except Exception:
        return ""
    return (row[0] or "") if row else ""


def _row_pinned(c, item_id):
    if item_id == PIN_TURN_ID or _is_pin(c, item_id):
        return True
    try:
        row = c.execute("SELECT pinned FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    except Exception:
        return False
    return bool(row and int(row[0] or 0) == 1)


def _scoped_pin_id(c, base_id, chain_id=""):
    eff = _norm_chain(chain_id)
    if eff == "session":
        eff = ""
    row = c.execute("SELECT coalesce(chain_id, '') FROM board_items WHERE item_id=?", (base_id,)).fetchone()
    if not row or _norm_chain(row[0]) == eff:
        return base_id
    if not eff:
        return base_id
    suffix = hashlib.sha1(eff.encode()).hexdigest()[:6]
    return f"{base_id}_{suffix}"


def _find_folder_row(c, uid, slug, chain_id=None):
    slug = _clean_project(slug)
    if not slug:
        return None
    rows = c.execute(
        "SELECT item_id, body, coalesce(chain_id, '') FROM board_items "
        "WHERE removed=0 AND (item_id=? OR (kind='folder' AND lower(coalesce(project,''))=?))",
        (_folder_id(slug), slug),
    ).fetchall()
    if not rows:
        return None
    if chain_id in (None, "", "session"):
        if chain_id == "":
            for r in rows:
                if _norm_chain(r[2]) == "":
                    return r[0]
            return None
        return rows[0][0]
    is_prim = is_primary_chain(uid, chain_id)
    for r in rows:
        if _item_visible({"item_id": r[0], "body": r[1], "chain_id": r[2]}, chain_id, is_primary=is_prim):
            return r[0]
    return None


def _ensure_project_folder(c, uid, slug, chain_id="", title="", body="", actor_id=""):
    """Ensure a chain-scoped project folder (+ conn + map stub) exists for slug on chain_id.
    Returns (folder_item_id, created_bool). Never modifies rows of another chain."""
    slug = _clean_project(slug)
    if not slug:
        raise ValueError("folder needs project slug ^[a-z0-9_-]{1,24}$")
    eff = _norm_chain(chain_id)
    if eff == "session":
        eff = ""
    existing = _find_folder_row(c, uid, slug, chain_id=eff or None)
    if existing:
        return existing, False
    fid = _scoped_pin_id(c, _folder_id(slug), eff)
    stamp = _stamp_now()
    ftitle = _strip_by(title) or slug
    fbody = _strip_by(body) or ftitle
    c.execute(
        "INSERT OR REPLACE INTO board_items "
        "(item_id, kind, title, body, status, updated_at, removed, important, priority, parent_id, project, pinned, created_at, created_by, chain_id) "
        "VALUES (?,?,?,?, '', ?, 0, 0, 2, '', ?, 1, ?, ?, ?)",
        (fid, "folder", ftitle, fbody, stamp, slug, stamp, actor_id or "", eff),
    )
    _ensure_conn(c, slug, chain_id=eff)
    if slug != "skv" or (eff and not is_primary_chain(uid, eff)):
        _ensure_map_stub(c, slug, chain_id=eff)
    return fid, True


def _insert_pin(c, item_id, kind, title, body, project, chain_id=""):
    eff = _norm_chain(chain_id)
    if eff == "session":
        eff = ""
    row = c.execute("SELECT removed, coalesce(chain_id, '') FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    if row:
        if row[0] and _norm_chain(row[1]) == eff:
            c.execute("UPDATE board_items SET removed=0, pinned=1 WHERE item_id=?", (item_id,))
        return
    stamp = _stamp_now()
    c.execute(
        "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, priority, parent_id, project, pinned, created_at, chain_id) "
        "VALUES (?,?,?,?, '', ?, 0, 0, 2, '', ?, 1, ?, ?)",
        (item_id, kind, title, body, stamp, project, stamp, eff),
    )


def _ensure_folder_row(c, slug, title, body, chain_id=""):
    _insert_pin(c, _scoped_pin_id(c, _folder_id(slug), chain_id), "folder", title, body, slug, chain_id=chain_id)


def _ensure_conn(c, slug, chain_id=""):
    _insert_pin(c, _scoped_pin_id(c, _conn_id(slug), chain_id), "note", "подключения", "подключения: имена сервисов и кто ими владеет", slug, chain_id=chain_id)


def _ensure_map_stub(c, slug, chain_id=""):
    _insert_pin(
        c, _scoped_pin_id(c, _map_id(slug), chain_id), "map", slug + " map",
        "цель, части, где файлы, кто что делает, сервисы, решения", slug, chain_id=chain_id,
    )


def _ensure_code_map(c):
    row = c.execute("SELECT item_id FROM board_items WHERE item_id='MAP_SKV_CODE'").fetchone()
    if row:
        c.execute("UPDATE board_items SET kind='map', pinned=1, project='skv', removed=0 WHERE item_id='MAP_SKV_CODE'")
        return
    _insert_pin(c, "MAP_SKV_CODE", "map", "SKV code map", MAP_SKV_TEMPLATE, "skv")


def _migrate_projects(c):
    hist = {r[1] for r in c.execute("PRAGMA table_info(board_history)")}
    if "actor_id" not in hist:
        c.execute("ALTER TABLE board_history ADD COLUMN actor_id TEXT DEFAULT ''")
    c.execute("CREATE TABLE IF NOT EXISTS board_sess (session TEXT PRIMARY KEY, active_project TEXT DEFAULT '', board_h TEXT DEFAULT '', turn_n INTEGER DEFAULT 0, seen INTEGER DEFAULT 0, layer_shown INTEGER DEFAULT 0, pinned INTEGER DEFAULT 0, layer_base INTEGER DEFAULT 0, proj_h TEXT DEFAULT '')")
    c.execute("CREATE TABLE IF NOT EXISTS board_layer_meta (scope TEXT PRIMARY KEY, last_edited_by TEXT DEFAULT '', changed_ids TEXT DEFAULT '[]', changed_summary TEXT DEFAULT '', updated_at TEXT DEFAULT '')")
    cols = {r[1] for r in c.execute("PRAGMA table_info(board_sess)")}
    if "layer_shown" not in cols:
        try:
            c.execute("ALTER TABLE board_sess ADD COLUMN layer_shown INTEGER DEFAULT 0")
        except Exception:
            pass
    if "pinned" not in cols:
        try:
            c.execute("ALTER TABLE board_sess ADD COLUMN pinned INTEGER DEFAULT 0")
        except Exception:
            pass
    if "layer_base" not in cols:
        try:
            c.execute("ALTER TABLE board_sess ADD COLUMN layer_base INTEGER DEFAULT 0")
        except Exception:
            pass
    if "proj_h" not in cols:
        try:
            c.execute("ALTER TABLE board_sess ADD COLUMN proj_h TEXT DEFAULT ''")
        except Exception:
            pass
    try:
        c.execute("CREATE INDEX IF NOT EXISTS ix_board_proj_st ON board_items(removed, project, status)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_board_chain ON board_items(removed, chain_id, status)")
    except Exception:
        pass
    if not c.execute("SELECT 1 FROM board_history WHERE action='migrate_t86b' LIMIT 1").fetchone():
        c.execute(
            "UPDATE board_items SET project='skv' WHERE coalesce(project,'') IN ('', 'inbox') AND ("
            "item_id GLOB 'T*' OR item_id GLOB 'B*' OR item_id GLOB 'GB*' OR "
            "item_id IN ('MAP_SKV_CODE','R_server','R_ownerkey','R_backup','R_xai'))"
        )
        c.execute("UPDATE board_items SET project='inbox' WHERE coalesce(project,'')=''")
        c.execute("UPDATE board_items SET kind='map', pinned=1, project='skv' WHERE item_id='MAP_SKV_CODE'")
        c.execute("UPDATE board_items SET pinned=1 WHERE item_id=?", (PIN_TURN_ID,))
        try:
            c.execute("UPDATE board_items SET pinned=1 WHERE idem_key=?", (PIN_TURN_KEY,))
        except Exception:
            pass
        _ensure_folder_row(c, "skv", "SKV Network", "SKV memory line. triggers: /root/skv-core, mcp_skv, graphify, step_zero, cube_, skv.network")
        _ensure_folder_row(c, "inbox", "Inbox", "Unsorted. triggers:")
        _ensure_conn(c, "skv")
        _ensure_conn(c, "inbox")
        _ensure_code_map(c)
        c.execute("INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES ('*','migrate_t86b','project column + P_SKV P_INBOX',datetime('now'),'')")
    else:
        _ensure_folder_row(c, "skv", "SKV Network", "SKV memory line. triggers: /root/skv-core, mcp_skv, graphify, step_zero, cube_, skv.network")
        _ensure_folder_row(c, "inbox", "Inbox", "Unsorted. triggers:")
        _ensure_conn(c, "skv")
        _ensure_conn(c, "inbox")
        _ensure_code_map(c)
    c.commit()


_STOP_WORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "will", "your", "you", "are", "not",
    "что", "как", "для", "при", "или", "его", "она", "они", "тут", "там", "так", "уже", "еще", "ещё",
    "надо", "нужно", "можно", "будет", "было", "есть", "если", "только", "тоже",
})


def _note_tokens(s):
    return {w for w in re.findall(r"[a-zа-яё0-9]{3,}", (s or "").lower()) if w not in _STOP_WORDS and w not in _BOILER}


def _jaccard(a, b):
    ta, tb = _note_tokens(a), _note_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def _chain_filter_sql(chain_id="", is_primary=False):
    ch = _norm_chain(chain_id)
    if not ch or ch == "session":
        return "", ()
    if is_primary:
        return " AND coalesce(chain_id,'') IN ('', ?)", (ch,)
    return " AND coalesce(chain_id,'')=?", (ch,)


def _open_notes(c, project, chain_id="", is_primary=False, now=None):
    _expire_notes(c, now=now)
    csql, cargs = _chain_filter_sql(chain_id, is_primary)
    rows = c.execute(
        "SELECT item_id, title, body, coalesce(expires_at, '') FROM board_items WHERE removed=0 AND kind='note' AND coalesce(pinned,0)=0 "
        "AND coalesce(project,'inbox')=? AND lower(coalesce(status,'')) NOT IN ('done','parked','cancelled','expired')" + csql,
        (project or "inbox",) + cargs,
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows if not _is_expired(r[3], now=now)]


def _count_open_notes(c, project, chain_id="", is_primary=False):
    return len(_open_notes(c, project, chain_id, is_primary))


def _open_tasks(c, project, chain_id="", is_primary=False):
    csql, cargs = _chain_filter_sql(chain_id, is_primary)
    return c.execute(
        "SELECT item_id, created_at FROM board_items WHERE removed=0 AND kind='task' "
        "AND coalesce(project,'inbox')=? AND lower(coalesce(status,'')) IN ('todo','doing','blocked','open','in_progress')" + csql + " "
        "ORDER BY coalesce(created_at,''), item_id",
        (project or "inbox",) + cargs,
    ).fetchall()


def _count_open_tasks(c, project, chain_id="", is_primary=False):
    return len(_open_tasks(c, project, chain_id, is_primary))


def _oldest_open_task_ids(c, project, n=5, chain_id="", is_primary=False):
    return [r[0] for r in _open_tasks(c, project, chain_id, is_primary)[: max(1, min(int(n), 8))]]


def _note_cap_hint(c, project, text="", chain_id="", is_primary=False):
    merge_id = _suggest_merge_id(c, project, text, chain_id, is_primary)
    extra = " merge into %s" % merge_id if merge_id else ""
    return (
        "В папке %s уже 10 открытых заметок:%s; сначала закрой устаревшую (done/cancel <ID>: ...) "
        "или обнови существующую (update <ID>: ...) или merge into <ID>"
        % (project, extra)
    )


def _suggest_merge_id(c, project, text="", chain_id="", is_primary=False):
    rows = _open_notes(c, project, chain_id, is_primary)
    if not rows:
        return ""
    best_id, best = rows[0][0], -1.0
    for item_id, title, body in rows:
        score = _jaccard(text, (title or "") + " " + (body or ""))
        if score > best:
            best, best_id = score, item_id
    return best_id


def merge_note(uid, item_id, text, actor_id="", chain_id=""):
    item_id = re.sub(r"[^A-Za-z0-9_.-]", "", item_id or "")[:40]
    extra = _strip_by(text or "")
    if not item_id:
        raise ValueError("merge needs item_id")
    if len(extra) < 3:
        raise ValueError("merge needs text of at least 3 characters")
    eff_chain = _norm_chain(chain_id)
    if eff_chain == "session":
        eff_chain = ""
    is_prim = _chain_scope_is_primary(uid, eff_chain) if eff_chain else False
    c = _conn(uid)
    try:
        row = c.execute(
            "SELECT kind, body, status, coalesce(chain_id, '') FROM board_items WHERE item_id=? AND removed=0",
            (item_id,),
        ).fetchone()
        if not row or (eff_chain and not _item_visible({"item_id": item_id, "body": row[1], "chain_id": row[3]}, eff_chain, is_primary=is_prim)):
            raise KeyError(item_id)
        if row[0] != "note":
            raise ValueError("merge only appends to a note")
        stamp = _stamp_now()
        date = (stamp or "")[:10]
        block = "\n[%s] %s" % (date, extra)
        c.execute(
            "UPDATE board_items SET body=coalesce(body,'')||?, updated_at=?, rev=coalesce(rev,0)+1 WHERE item_id=?",
            (block, stamp, item_id),
        )
        c.execute(
            "INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES (?,?,?,?,?)",
            (item_id, "merge", extra[:300], stamp, actor_id or ""),
        )
        _record_layer_edit(c, "board:" + eff_chain, (actor_id or "").strip(), item_id, ("merge %s %s" % (item_id, extra[:60])).strip())
        c.commit()
        cur = c.execute("SELECT " + ", ".join(FIELDS) + " FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    finally:
        c.close()
    return {"id": item_id, "action": "merge", "item": dict(zip(FIELDS, cur)) if cur else {}}


def move_item(uid, item_id, project, actor_id="", chain_id=""):
    """Move a non-pinned board card (task/note/resource) to another project folder."""
    item_id = re.sub(r"[^A-Za-z0-9_.-]", "", item_id or "")[:40]
    slug = _clean_project(project)
    if not item_id:
        raise ValueError("move needs item_id")
    if not slug:
        raise ValueError("move needs target project slug ^[a-z0-9_-]{1,24}$")
    eff_chain = _norm_chain(chain_id)
    if eff_chain == "session":
        eff_chain = ""
    is_prim = _chain_scope_is_primary(uid, eff_chain) if eff_chain else False
    c = _conn(uid)
    try:
        row = c.execute(
            "SELECT kind, body, status, coalesce(chain_id, ''), coalesce(project, 'inbox') "
            "FROM board_items WHERE item_id=? AND removed=0",
            (item_id,),
        ).fetchone()
        if not row or (eff_chain and not _item_visible({"item_id": item_id, "body": row[1], "chain_id": row[3]}, eff_chain, is_primary=is_prim)):
            raise KeyError(item_id)
        if _row_pinned(c, item_id) or row[0] in ("folder", "map"):
            raise ValueError("cannot move pinned/folder/map item %s" % item_id)
        old_proj = row[4] or "inbox"
        if slug and slug != "inbox":
            _ensure_project_folder(c, uid, slug, chain_id=eff_chain, actor_id=actor_id)
        stamp = _stamp_now()
        c.execute(
            "UPDATE board_items SET project=?, updated_at=?, rev=coalesce(rev,0)+1 WHERE item_id=?",
            (slug, stamp, item_id),
        )
        c.execute(
            "INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES (?,?,?,?,?)",
            (item_id, "move", f"{old_proj} -> {slug}", stamp, actor_id or ""),
        )
        _record_layer_edit(c, "board:" + eff_chain, (actor_id or "").strip(), item_id, f"move {item_id} {old_proj}->{slug}")
        c.commit()
        cur = c.execute("SELECT " + ", ".join(FIELDS) + " FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    finally:
        c.close()
    return {"id": item_id, "action": "move", "from_project": old_proj, "project": slug, "item": dict(zip(FIELDS, cur)) if cur else {}}


def cleanup(uid, ops, actor_id="", chain_id="", key_id="", author_kind="agent", session_id=""):
    """T143 batch housekeeping cleanup: execute multiple close/cancel/park/remove/merge/move ops in one call."""
    if isinstance(ops, str):
        try:
            ops = json.loads(ops)
        except Exception as exc:
            raise ValueError("cleanup ops must be a JSON list of operations") from exc
    if not isinstance(ops, list) or not ops:
        raise ValueError("cleanup needs a non-empty ops list")
    if len(ops) > 30:
        raise ValueError("cleanup supports at most 30 ops per call")
    applied = []
    errors = []
    for idx, raw in enumerate(ops):
        if not isinstance(raw, dict):
            errors.append({"index": idx, "error": "op must be an object"})
            continue
        op = str(raw.get("op") or raw.get("action") or "").strip().lower()
        op = ALIASES.get(op, op)
        iid = str(raw.get("id") or raw.get("item_id") or "").strip()
        try:
            if op in ("done", "cancel"):
                res_text = str(raw.get("result") or raw.get("reason") or raw.get("text") or "closed in housekeeping").strip()
                got = act(
                    uid, iid, op, result=res_text, actor_id=actor_id,
                    author_kind=author_kind, chain_id=chain_id, key_id=key_id, session_id=session_id,
                )
                applied.append({"index": idx, "op": op, "id": iid, "result": got.get("action") or op})
            elif op in ("park", "remove"):
                got = act(
                    uid, iid, op, actor_id=actor_id,
                    author_kind=author_kind, chain_id=chain_id, key_id=key_id, session_id=session_id,
                )
                applied.append({"index": idx, "op": op, "id": iid, "result": got.get("action") or op})
            elif op == "move":
                target_proj = str(raw.get("project") or raw.get("to") or "").strip()
                got = move_item(uid, iid, target_proj, actor_id=actor_id, chain_id=chain_id)
                applied.append({"index": idx, "op": "move", "id": iid, "project": got.get("project")})
            elif op == "merge":
                src_id = str(raw.get("source_id") or raw.get("from_id") or "").strip()
                merge_txt = str(raw.get("text") or raw.get("result") or "").strip()
                if src_id and not merge_txt:
                    c = _conn(uid)
                    try:
                        srow = c.execute("SELECT title, body FROM board_items WHERE item_id=? AND removed=0", (src_id,)).fetchone()
                    finally:
                        c.close()
                    if not srow:
                        raise KeyError(src_id)
                    merge_txt = " — ".join(p for p in (srow[0] or "", srow[1] or "") if p.strip())[:800]
                got = merge_note(uid, iid, merge_txt, actor_id=actor_id, chain_id=chain_id)
                closed_src = ""
                if src_id and src_id != iid:
                    act(
                        uid, src_id, "cancel", result=f"merged into {iid}",
                        actor_id=actor_id, author_kind=author_kind, chain_id=chain_id,
                        key_id=key_id, session_id=session_id,
                    )
                    closed_src = src_id
                applied.append({"index": idx, "op": "merge", "id": iid, "merged_from": closed_src})
            else:
                errors.append({"index": idx, "id": iid, "error": f"unsupported cleanup op: {op}"})
        except Exception as exc:
            errors.append({"index": idx, "op": op, "id": iid, "error": str(exc)})
    return {
        "action": "cleanup",
        "ok": len(errors) == 0,
        "count": len(applied),
        "applied": applied,
        "errors": errors,
    }


def pin_project(uid, session_id, project, pin=True, chain_id=None):
    raw_proj = (project or "").strip()
    slug = _clean_project(raw_proj)
    if raw_proj and not slug:
        raise ValueError("invalid project slug: use ^[a-z0-9_-]{1,24}$")
    eff_chain = _norm_chain(chain_id)
    if eff_chain == "session":
        eff_chain = ""
    folder_created = False
    if pin and slug and not _folder_exists(uid, slug, chain_id=eff_chain or None):
        c = _conn(uid)
        try:
            fid, folder_created = _ensure_project_folder(c, uid, slug, chain_id=eff_chain)
            if folder_created:
                c.execute(
                    "INSERT INTO board_history (item_id, action, text, ts, actor_id) VALUES (?,?,?,datetime('now'),?)",
                    (fid, "create_folder", slug, ""),
                )
            c.commit()
        finally:
            c.close()
    st = _sess_load(uid, session_id, chain_id=eff_chain or None)
    target = slug or st.get("active_project") or "inbox"
    if pin:
        _sess_save(
            uid, session_id, target,
            st.get("board_h") or "", st.get("turn_n") or 0, st.get("seen") or 0,
            layer_shown=st.get("layer_shown") or 0, pinned=1,
            chain_id=eff_chain or None,
        )
        return {"action": "pin", "project": target, "pinned": True, "folder_created": folder_created}
    _sess_save(
        uid, session_id, target,
        st.get("board_h") or "", st.get("turn_n") or 0, st.get("seen") or 0,
        layer_shown=st.get("layer_shown") or 0, pinned=0,
        chain_id=eff_chain or None,
    )
    return {"action": "unpin", "project": target, "pinned": False}


def _dup_note(c, project, text, chain_id="", is_primary=False):
    for item_id, title, body in _open_notes(c, project, chain_id, is_primary):
        if _jaccard(text, (title or "") + " " + (body or "")) >= 0.75:
            return item_id
    return ""


def parse_note(raw):
    """'-', '@slug', 'done <ID>: ...', 'cancel <ID>: ...', 'update <ID>: ...', 'map:', 'map_ok', 'conn:', or a new note."""
    s = _strip_by(raw or "")
    if not s or s == "-":
        return {"op": "noop"}
    low = s.lower()
    if re.match(r"^remind\b", low):
        return {"op": "noop"}
    matched = re.match(r"^@([a-z0-9_-]{1,24})\s*(?::\s*(.*))?$", s, re.I)
    if matched:
        return {"op": "switch", "project": matched.group(1).lower(), "text": (matched.group(2) or "").strip()}
    sw = re.match(r"^switch(?:\s+([a-z0-9_-]{0,24}))?\s*(?::\s*(.*))?$", s, re.I)
    if sw:
        return {"op": "switch", "project": (sw.group(1) or "").lower(), "text": (sw.group(2) or "").strip()}
    if low == "map_ok":
        return {"op": "map_ok"}
    if re.match(r"^map\s+", low) and not low.startswith("map:"):
        try:
            from app import project_map as _pm
            pmap = _pm.parse_command(s)
        except Exception:
            pmap = None
        if pmap:
            return pmap
    if low.startswith("map:"):
        return {"op": "map", "text": s.split(":", 1)[1].strip()}
    if low.startswith("conn:"):
        return {"op": "conn", "text": s.split(":", 1)[1].strip()}
    if low.startswith("waiting:"):   # T93-ORIENT: agent status marker, not a board note
        try:
            from app import workdesk as _wd
            if _wd.enabled():
                return {"op": "waiting", "text": s.split(":", 1)[1].strip()}
        except Exception:
            pass
    if re.match(r"^unpin\b", low):
        return {"op": "unpin"}
    pin_m = re.match(r"^pin(?:\s+([a-z0-9_-]{1,24}))?\s*$", s, re.I)
    if pin_m:
        return {"op": "pin", "project": (pin_m.group(1) or "").lower()}
    merge_m = re.match(r"^merge\s+into\s+([A-Za-z0-9_.-]{1,40})\s*:\s*(.*)$", s, re.I)
    if merge_m:
        return {"op": "merge", "id": merge_m.group(1), "text": merge_m.group(2).strip()}
    verb = re.match(r"^(done|cancel|update)\s+([A-Za-z0-9_.-]{1,40})\s*:\s*(.*)$", s, re.I)
    if verb:
        return {"op": verb.group(1).lower(), "id": verb.group(2), "text": verb.group(3).strip()}
    if low in _BOILER:
        return {"op": "boiler", "reason": "note is a filler; use '-' or a durable decision"}
    if len(s) < 12:
        return {"op": "short", "reason": "note shorter than 12 characters; use '-' or a durable note"}
    return {"op": "add", "text": s}


def _is_hook_source(source):
    s = (source or "").strip().lower()
    return s.startswith("hook:") or s.startswith("hook/") or s == "hook" or s.startswith("guard2_ext") or s.startswith("ext:") or s == "ext"


def coerce_note(note, source=""):
    if note is None:
        return "-"
    s = str(note).strip()
    if not s:
        return "-"
    return str(note)


def _folder_exists(uid, slug, chain_id=None):
    slug = _clean_project(slug)
    if not slug:
        return False
    c = _conn(uid)
    try:
        return bool(_find_folder_row(c, uid, slug, chain_id=chain_id))
    finally:
        c.close()


def _exists(uid, item_id, chain_id=None):
    c = _conn(uid)
    try:
        row = c.execute("SELECT body, coalesce(chain_id, '') FROM board_items WHERE item_id=? AND removed=0", (item_id,)).fetchone()
    finally:
        c.close()
    if not row:
        return False
    if chain_id in (None, "", "session"):
        return True
    is_prim = is_primary_chain(uid, chain_id)
    return _item_visible({"item_id": item_id, "body": row[0], "chain_id": row[1]}, chain_id, is_primary=is_prim)


def _pinned_id(uid, item_id):
    if item_id == PIN_TURN_ID:
        return True
    c = _conn(uid)
    try:
        return _row_pinned(c, item_id)
    finally:
        c.close()


def _similar_ids(uid, project, needle, chain_id=None):
    rows = [i for i in items(uid, chain_id=chain_id) if (i.get("project") or "inbox") == (project or "inbox")]
    needle = (needle or "").lower()
    near = [i["item_id"] for i in rows if needle and (needle in i["item_id"].lower() or i["item_id"].lower() in needle)]
    if not near:
        near = [i["item_id"] for i in rows if i.get("kind") == "task"][:8]
    return near[:8]


def _triggers_of(body):
    matched = re.search(r"triggers:\s*(.*)$", body or "", re.I | re.M)
    if not matched:
        return []
    return [part.strip() for part in matched.group(1).split(",") if part.strip()]


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(x) for x in value if x)
    return str(value)


def _trigger_project(uid, blob, chain_id=None):
    low = (blob or "").lower()
    if not low.strip():
        return ""
    tables = {}
    for item in items(uid, True, chain_id=chain_id):
        if item.get("kind") != "folder":
            continue
        slug = (item.get("project") or "").strip().lower()
        if not slug:
            continue
        toks = list(_triggers_of(item.get("body") or ""))
        if slug == "skv":
            toks.extend(_SKV_TRIGGERS)
        if slug == "tires":
            toks.extend(_TIRE_TRIGGERS)
        tables[slug] = toks
    best = []
    for slug, toks in tables.items():
        paths = [t for t in toks if t.startswith("/")]
        keys = [t for t in toks if not t.startswith("/")]
        path_hit = sum(1 for p in paths if p.lower() in low)
        key_hit = sum(1 for k in keys if k.lower() in low)
        slug_hit = 0
        if slug != "inbox" and len(slug) >= 3:
            variants = {slug}
            if "-" in slug or "_" in slug:
                variants.add(slug.replace("-", "_"))
                variants.add(slug.replace("_", "-"))
                variants.add(re.sub(r"[-_]+", " ", slug))
            for v in variants:
                if re.search(r"(?<![a-zа-яё0-9_])" + re.escape(v) + r"(?![a-zа-яё0-9_])", low):
                    slug_hit = 1
                    break
        if path_hit >= 1 or slug_hit >= 1 or key_hit >= 2:
            best.append((path_hit * 10 + slug_hit * 5 + key_hit, slug))
    if not best:
        return ""
    best.sort(reverse=True)
    if len(best) > 1 and best[0][0] == best[1][0]:
        return ""
    return best[0][1]


def _mentioned_project(uid, blob, chain_id=None):
    if not blob:
        return ""
    hits = []
    for item in items(uid, True, chain_id=chain_id):
        iid = item.get("item_id") or ""
        if len(iid) < 2:
            continue
        if re.search(r"(?<![A-Za-z0-9_])" + re.escape(iid) + r"(?![A-Za-z0-9_])", blob):
            hits.append(item)
    if not hits:
        return ""
    hits.sort(key=lambda i: -len(i["item_id"]))
    return hits[0].get("project") or "inbox"


def _sess_key(uid, session_id, chain_id=None):
    base = session_id or ""
    eff = _norm_chain(chain_id)
    if not eff or eff == "session":
        return base
    if is_primary_chain(uid, eff):
        return base
    return f"{base}::chain:{eff}"


def session_project(uid, session_id, chain_id=None):
    try:
        skey = _sess_key(uid, session_id, chain_id=chain_id)
        c = _conn(uid)
        try:
            row = c.execute("SELECT active_project FROM board_sess WHERE session=?", (skey,)).fetchone()
        finally:
            c.close()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _fallback_active_project(uid, chain_id=None, now=None):
    """When unpinned active_project would land on an empty 'inbox', recover to the
    most active visible project on this chain_id (preserving chain isolation)."""
    try:
        all_items = items(uid, True, chain_id=chain_id, now=now)
    except Exception:
        return "inbox"
    stats = {}
    for it in all_items:
        slug = (it.get("project") or "inbox").strip().lower() or "inbox"
        kind = it.get("kind") or ""
        status = it.get("status") or ""
        is_open_task = kind == "task" and status in OPEN
        is_open_note = (
            kind in ("note", "resource")
            and not int(it.get("pinned") or 0)
            and status not in _CLOSED
            and not _is_expired(it.get("expires_at"), now=now)
        )
        if not is_open_task and not is_open_note:
            continue
        cur = stats.setdefault(slug, [0, 0, ""])
        if is_open_task:
            cur[0] += 1
        else:
            cur[1] += 1
        upd = str(it.get("updated_at") or "")
        if upd > cur[2]:
            cur[2] = upd
    inbox_s = stats.get("inbox")
    if inbox_s and (inbox_s[0] + inbox_s[1]) > 0:
        return "inbox"
    candidates = [
        (v[0] + v[1], v[0], v[2], slug)
        for slug, v in stats.items()
        if slug != "inbox" and (v[0] + v[1]) > 0
    ]
    if not candidates:
        return "inbox"
    candidates.sort(reverse=True)
    return candidates[0][3]


def detect_project(uid, message, search_as, note, prev_project, pinned=False, chain_id=None):
    parsed = note if isinstance(note, dict) else parse_note(coerce_note(note, ""))
    if parsed.get("op") == "switch" and _folder_exists(uid, parsed.get("project") or "", chain_id=chain_id):
        return parsed["project"]
    if parsed.get("op") == "pin" and _clean_project(parsed.get("project") or ""):
        return _clean_project(parsed["project"])
    blob_sa = _as_text(search_as)
    tag = re.search(r"\[project:([a-z0-9_-]{1,24})\]", (blob_sa or "") + " " + (message or ""), re.I)
    if tag and _folder_exists(uid, tag.group(1).lower(), chain_id=chain_id):
        return tag.group(1).lower()
    if pinned and prev_project and _folder_exists(uid, prev_project, chain_id=chain_id):
        return prev_project
    note_text = note if isinstance(note, str) else ""
    mentioned = _mentioned_project(uid, " ".join([message or "", blob_sa or "", note_text]), chain_id=chain_id)
    if mentioned:
        return mentioned
    guess = _trigger_project(uid, (message or "") + " " + (blob_sa or ""), chain_id=chain_id)
    if guess:
        return guess
    if prev_project and prev_project != "inbox" and _folder_exists(uid, prev_project, chain_id=chain_id):
        return prev_project
    return _fallback_active_project(uid, chain_id=chain_id)


def _block(reason, code=""):
    out = {"verdict": "revise", "saved": False, "seal": None, "reason": reason, "board_note_blocked": True}
    if code:
        out["code"] = code
    return out


def shelf_exists(uid):
    name = _sh._name(uid)
    if not name:
        return False
    return os.path.isfile(os.path.join(_sh.BASE_DIR, name + ".db"))


def gate_note(uid, note, saving=False, source="", implicit=False, has_agents=False, actor_id="", user_message="", search_as="", session_id="", chain_id=""):
    """None when the note may be saved. A revise dict when the turn must not be saved."""
    note = coerce_note(note, source)
    parsed = parse_note(note)
    if parsed["op"] == "noop":
        return None
    # A single-call turn applies the note before the answer exists. saving stays
    # in the signature so older callers still pass it.
    if parsed["op"] in ("empty", "boiler", "short"):
        return _block(parsed.get("reason") or "note was refused")
    ch = _norm_chain(chain_id)
    ch_opt = None if ch in ("", "session") else ch
    is_prim = _chain_scope_is_primary(uid, ch_opt) if ch_opt else False
    prev = session_project(uid, session_id, chain_id=ch_opt)
    st = _sess_load(uid, session_id, chain_id=ch_opt)
    project = detect_project(uid, user_message, search_as, note, prev, pinned=bool(st.get("pinned")), chain_id=ch_opt)
    mutating = parsed["op"] != "noop"
    if mutating and has_agents and (implicit or not (actor_id or "").strip()):
        return _block("IDENTIFY_REQUIRED", code="IDENTIFY_REQUIRED")
    if parsed["op"] == "switch" and not _folder_exists(uid, parsed.get("project") or "", chain_id=ch_opt):
        return _block("no folder %s; create it with board_act action=add kind=folder" % (parsed.get("project") or ""))
    if parsed["op"] == "pin" and parsed.get("project") and not _clean_project(parsed.get("project") or ""):
        return _block("invalid project slug %s; use ^[a-z0-9_-]{1,24}$" % (parsed.get("project") or ""))
    if parsed["op"] in ("done", "cancel", "update", "merge"):
        if not _exists(uid, parsed["id"], chain_id=ch_opt):
            near = _similar_ids(uid, project, parsed["id"], chain_id=ch_opt)
            return _block("unknown id %s; open in this folder: %s" % (parsed["id"], ", ".join(near)))
        if parsed["op"] in ("done", "cancel") and _pinned_id(uid, parsed["id"]):
            return _block("pinned item is never closed")
        if parsed["op"] in ("done", "cancel") and len((parsed.get("text") or "").strip()) < 3:
            return _block("cancel reason must be at least 3 characters" if parsed["op"] == "cancel" else "done needs a result of at least 3 characters")
        if parsed["op"] == "merge" and len((parsed.get("text") or "").strip()) < 3:
            return _block("merge into <ID> needs text of at least 3 characters")
    if parsed["op"] == "pmap":
        blob = " ".join(str(parsed.get(k) or "") for k in ("title", "summary", "aliases", "label", "id", "src", "dst"))
        if _SECRET_NOTE.search(blob):
            return _block("map rejects secrets, tokens, urls and addresses; use [vault:name]")
        if parsed.get("cmd") == "error":
            return _block(parsed.get("error") or "unknown map command")
        return None
    if parsed["op"] == "conn" and _SECRET_NOTE.search(parsed.get("text") or ""):
        return _block("connections line rejects secrets, tokens and addresses")
    if parsed["op"] == "conn" and len((parsed.get("text") or "").strip()) < 3:
        return _block("connections text is too short")
    if parsed["op"] == "map":
        limit = 4000 if project == "skv" else 1200
        if len(parsed.get("text") or "") < 12:
            return _block("map text is too short")
        if len(parsed.get("text") or "") > limit:
            return _block("project map is a one-pager of at most %d characters" % limit)
    if parsed["op"] == "add" or (parsed["op"] == "switch" and len(parsed.get("text") or "") >= 12):
        target = parsed.get("project") or project
        c = _conn(uid)
        try:
            if _count_open_notes(c, target, ch_opt or "", is_prim) >= MAX_OPEN_NOTES_PER_FOLDER and not _dup_note(c, target, parsed.get("text") or "", ch_opt or "", is_prim):
                return _block(_note_cap_hint(c, target, parsed.get("text") or "", ch_opt or "", is_prim), code="NOTE_CAP")
        finally:
            c.close()
    return None


def _touch_updated(c, item_id):
    c.execute("UPDATE board_items SET updated_at=? WHERE item_id=?", (_stamp_now(), item_id))


def commit_note(uid, note, actor_id="", event_id="", session_id="", msg_ref="", user_message="", search_as="", chain_id="", key_id="", author_kind="agent", source=""):
    note = coerce_note(note, source)
    parsed = parse_note(note)
    ch = _norm_chain(chain_id)
    ch_opt = None if ch in ("", "session") else ch
    st = _sess_load(uid, session_id, chain_id=ch_opt)
    project = detect_project(uid, user_message, search_as, note, session_project(uid, session_id, chain_id=ch_opt), pinned=bool(st.get("pinned")), chain_id=ch_opt)
    if parsed["op"] == "switch":
        project = parsed["project"] if _folder_exists(uid, parsed["project"], chain_id=ch_opt) else project
        if st.get("pinned") and project:
            pin_project(uid, session_id, project, pin=True, chain_id=ch_opt)
        if len(parsed.get("text") or "") >= 12:
            parsed = {"op": "add", "text": parsed["text"]}
        else:
            parsed = {"op": "noop"}
    if parsed["op"] in ("noop", "empty", "boiler", "short"):
        return {"project": project, "op": "noop"}
    idem = hashlib.sha1(("%s|%s|%s" % (session_id or "", msg_ref or (user_message or "")[:200], note)).encode()).hexdigest()[:16]
    text = _strip_by(parsed.get("text") or "")
    try:
        if parsed["op"] == "add":
            res = act(uid, "", "add", text, "note", text[:80], key=idem, actor_id=actor_id, event_id=event_id, project=project, chain_id=chain_id, key_id=key_id, author_kind=author_kind, session_id=session_id)
        elif parsed["op"] == "done":
            res = act(uid, parsed["id"], "done", result=text, actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind, session_id=session_id)
        elif parsed["op"] == "cancel":
            res = act(uid, parsed["id"], "cancel", result=text, actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind, session_id=session_id)
        elif parsed["op"] == "update":
            res = act(uid, parsed["id"], "update", text=text, actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind, session_id=session_id)
        elif parsed["op"] == "merge":
            res = merge_note(uid, parsed["id"], text, actor_id=actor_id or session_id, chain_id=chain_id)
        elif parsed["op"] == "pin":
            slug = parsed.get("project") or project
            res = pin_project(uid, session_id, slug, pin=True, chain_id=ch_opt)
            project = slug or project
        elif parsed["op"] == "unpin":
            res = pin_project(uid, session_id, project, pin=False, chain_id=ch_opt)
        elif parsed["op"] == "pmap":
            from app import project_map as _pm
            res = _pm.apply_uid(uid, parsed, project, actor_id=actor_id or session_id or "", chain_id=chain_id)
            if isinstance(res, dict) and not res.get("ok"):
                return {"project": project, "op": "pmap", "error": res.get("error") or "map command failed"}
        elif parsed["op"] == "map":
            res = act(uid, _map_id(project), "update", text=text[:4000], actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind, session_id=session_id)
        elif parsed["op"] == "map_ok":
            c = _conn(uid)
            try:
                _touch_updated(c, _map_id(project))
                c.commit()
            finally:
                c.close()
            res = {"id": _map_id(project), "action": "map_ok"}
        elif parsed["op"] == "conn":
            if _SECRET_NOTE.search(text):
                return {"project": project, "op": "conn", "error": "connections line rejects secrets, tokens and addresses"}
            res = act(uid, _conn_id(project), "update", text=text[:500], actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind, session_id=session_id)
        else:
            res = {"op": parsed["op"]}
    except (ValueError, KeyError) as exc:
        return {"project": project, "op": parsed["op"], "error": str(exc)}
    return {"project": project, "op": parsed["op"], "result": res}


def _short_ts(ts, with_time=True):
    s = (ts or "")[:16]
    if len(s) < 10:
        return ""
    mmdd = s[5:7] + "." + s[8:10]
    if with_time and len(s) >= 16:
        return mmdd + " " + s[11:16]
    return mmdd


def _attr_open(item, now=None):
    who = (item.get("created_by") or "").strip()
    bang = " !" if (item.get("priority") or 2) == 1 else ""
    st = item.get("status") or item.get("kind") or ""
    mark = (" +" + who) if who else ""
    ts = _short_ts(item.get("created_at"), True)
    if ts:
        mark += " " + ts
    ttl_s = _format_ttl_remaining(item.get("expires_at"), now=now)
    if ttl_s:
        mark += " " + ttl_s
    return "[%s %s%s%s] %s" % (item.get("item_id"), st, bang, mark, (item.get("title") or "")[:80])


def _attr_closed(item):
    mark = "✓" if item.get("status") == "done" else "✗"
    label = "done" if item.get("status") == "done" else "cancel"
    return "[%s %s +%s %s -> %s%s %s: %s]" % (
        item.get("item_id"), label, item.get("created_by") or "", _short_ts(item.get("created_at"), False),
        mark, item.get("closed_by") or "", _short_ts(item.get("closed_at"), True), (item.get("result") or "")[:80],
    )


def graph_stale_mark():
    try:
        graph_m = os.stat("/root/tools/graphify/out/graphify-out/graph.json").st_mtime
        head_m = os.stat("/root/skv-core/.git/refs/heads/main").st_mtime
    except OSError:
        return ""
    if head_m - graph_m > 86400:
        return " [graph_stale: >24h behind git HEAD]"
    return ""


def _map_debt(rows, project):
    mid = _map_id(project)
    mp = next((i for i in rows if i.get("item_id") == mid), None)
    nonempty = [i for i in rows if i.get("kind") in ("task", "note") and not int(i.get("pinned") or 0)]
    if nonempty and not mp:
        return "folder has no map"
    if not mp:
        return ""
    closed_after = [
        i for i in rows
        if i.get("kind") in ("task", "note") and i.get("status") in ("done", "cancelled")
        and (i.get("closed_at") or "") > (mp.get("updated_at") or "")
    ]
    if len(closed_after) >= 5:
        return "map_review: 5 items closed since the map"
    return ""


def active_map_card(uid, project, chain_id=None, max_chars=1600):
    """Compact living Project Map card (kind='map') for the active project, or None if empty."""
    proj = (project or "").strip().lower()
    if not uid or not proj:
        return None
    try:
        rows = [i for i in items(uid, True, chain_id=chain_id) if (i.get("project") or "inbox").strip().lower() == proj]
        mp = next((i for i in rows if i.get("item_id") == _map_id(proj)), None) or next((i for i in rows if i.get("kind") == "map"), None)
        if not mp:
            return None
        body = (mp.get("body") or "").strip()
        if not body or body.lower() in ("(пусто)", "empty", "-"):
            return None
        if mp.get("item_id") == "MAP_SKV_CODE":
            body = body + graph_stale_mark()
        return {
            "id": mp.get("item_id") or _map_id(proj),
            "project": proj,
            "text": body[:max_chars],
            "updated_at": str(mp.get("updated_at") or ""),
        }
    except Exception:
        return None


def update_project_map(uid, project, text, actor_id="", chain_id=""):
    """Update (or create) the living Project Map card (kind='map') for `project`."""
    proj = _clean_project(project) or "inbox"
    body = (text or "").strip()
    if not uid or not body:
        return None
    eff_chain = _norm_chain(chain_id)
    if eff_chain == "session":
        eff_chain = ""
    rows = [i for i in items(uid, True, chain_id=eff_chain or None) if (i.get("project") or "inbox").strip().lower() == proj]
    mp = next((i for i in rows if i.get("item_id") == _map_id(proj)), None) or next((i for i in rows if i.get("kind") == "map"), None)
    if mp:
        res = act(uid, item_id=mp["item_id"], action="update", text=body, actor_id=actor_id, chain_id=eff_chain)
        out = {"id": mp["item_id"], "project": proj, "updated": True}
    else:
        mid = _map_id(proj)
        res = act(uid, item_id=mid, action="add", kind="map", title=f"{proj} map", text=body, project=proj, actor_id=actor_id, chain_id=eff_chain)
        out = {"id": res.get("id") or mid, "project": proj, "created": True}
    if isinstance(res, dict) and res.get("truncated"):
        out["truncated"] = True
        out["warning"] = res.get("warning") or ""
    return out


def project_folder_line(uid, project, chain_id=None):
    rows = [i for i in items(uid, True, chain_id=chain_id) if (i.get("project") or "inbox") == project]
    folder = next((i for i in rows if i.get("kind") == "folder"), None)
    mp = next((i for i in rows if i.get("item_id") == _map_id(project)), None) or next((i for i in rows if i.get("kind") == "map"), None)
    mid = (mp or {}).get("item_id") or _map_id(project)
    title = (folder or {}).get("title") or project
    tasks = [i for i in rows if i.get("kind") == "task" and i.get("status") in OPEN]
    notes = [i for i in rows if i.get("kind") == "note" and not int(i.get("pinned") or 0) and i.get("status") not in _CLOSED]
    line = "%s (%s) | map:%s | open:%d tasks, %d notes" % (project, title, mid, len(tasks), len(notes))
    if len(line.encode()) > 170:
        line = "%s | map:%s | open:%d tasks, %d notes" % (project, mid, len(tasks), len(notes))
    return line


def folder_view(uid, project, compact=False, chain_id=None, now=None):
    all_items = items(uid, True, chain_id=chain_id, now=now)
    open_items = [i for i in all_items if i.get("status") not in _CLOSED and not _is_expired(i.get("expires_at"), now=now)]
    rows = [i for i in all_items if (i.get("project") or "inbox") == project]
    folder = next((i for i in rows if i.get("kind") == "folder"), None)
    mp = next((i for i in rows if i.get("item_id") == _map_id(project)), None) or next((i for i in rows if i.get("kind") == "map"), None)
    conn = next((i for i in rows if i.get("item_id") == _conn_id(project)), None) or next((i for i in rows if (i.get("item_id") or "").startswith(_conn_id(project) + "_")), None)
    t_cap = 5 if compact else 12
    c_cap = 2 if compact else 3
    tasks = [i for i in rows if i.get("kind") == "task" and i.get("status") in OPEN][:t_cap]
    notes_all = [
        i for i in rows
        if i.get("kind") in ("note", "resource") and not int(i.get("pinned") or 0)
        and i.get("status") not in _CLOSED and not _is_expired(i.get("expires_at"), now=now)
    ]
    notes = notes_all[:3] if compact else notes_all
    closed_all = [i for i in rows if i.get("status") in ("done", "cancelled")]
    archive_n = len(closed_all)
    closed_all.sort(key=lambda i: i.get("closed_at") or "")
    closed = closed_all[-c_cap:]
    others = []
    seen = set()
    for item in all_items:
        if item.get("kind") != "folder":
            continue
        slug = item.get("project") or ""
        if slug == project or slug in seen:
            continue
        seen.add(slug)
        n_open = sum(1 for i in open_items if (i.get("project") or "") == slug and i.get("kind") == "task" and i.get("status") in OPEN)
        others.append("%s (%d)" % (slug, n_open))
    map_body = ((mp or {}).get("body") or "")[: (220 if compact else 350)]
    if mp and mp.get("item_id") == "MAP_SKV_CODE":
        map_body += graph_stale_mark()
    lines = []
    if folder:
        lines.append(_attr_open(folder))
    if conn:
        lines.append("[подключения %s] %s" % (conn.get("item_id"), (conn.get("body") or "")[: (120 if compact else 200)]))
    if mp:
        lines.append("[%s] %s" % (mp.get("item_id"), map_body))
    lines.extend(_attr_open(i, now=now) for i in tasks)
    lines.extend(_attr_open(i, now=now) for i in notes)
    lines.extend(_attr_closed(i) for i in closed)
    if archive_n:
        lines.append("archive: %d closed; board_list(status=\"done\")" % archive_n)
    if others:
        lines.append("other_projects: " + ", ".join(others))
    debt = _map_debt(rows, project)
    if debt:
        lines.append(debt)
    out = {
        "project": project,
        "map_id": _map_id(project),
        "connections": (conn or {}).get("body") or "",
        "map": map_body,
        "lines": lines,
        "other_projects": ", ".join(others),
        "map_review": debt,
        "archive_count": archive_n,
        "archive": "board_list(status=\"done\")",
    }
    return out


def _record_layer_edit(c, scope, editor, item_id="", summary=""):
    try:
        prev = c.execute(
            "SELECT last_edited_by, changed_ids FROM board_layer_meta WHERE scope=?",
            (scope,),
        ).fetchone()
        ids = []
        if prev and prev[1]:
            try:
                ids = list(json.loads(prev[1]))
            except Exception:
                ids = []
        if prev and (prev[0] or "").strip().lower() != (editor or "").strip().lower():
            ids = []
        if item_id:
            if item_id in ids:
                ids.remove(item_id)
            ids.append(item_id)
            ids = ids[-10:]
        c.execute(
            "INSERT OR REPLACE INTO board_layer_meta (scope, last_edited_by, changed_ids, changed_summary, updated_at) VALUES (?,?,?,?,?)",
            (scope, (editor or "").strip(), json.dumps(ids, ensure_ascii=False), (summary or "")[:160], _stamp_now()),
        )
    except Exception:
        pass


def record_project_edit(uid, project, editor="", item_id="", summary="", chain_id=""):
    """Record an external/internal project-layer edit (e.g. from project_map or profile)."""
    if not uid:
        return
    try:
        c = _conn(uid)
        try:
            eff_chain = _norm_chain(chain_id)
            if eff_chain == "session":
                eff_chain = ""
            _record_layer_edit(c, "project:" + (project or "inbox") + ":" + eff_chain, editor, item_id, summary)
            c.commit()
        finally:
            c.close()
    except Exception:
        pass


def _get_layer_meta(uid, scope):
    empty = {"last_edited_by": "", "changed_ids": [], "changed_summary": "", "updated_at": ""}
    try:
        c = _conn(uid)
        try:
            row = c.execute(
                "SELECT last_edited_by, changed_ids, changed_summary, updated_at FROM board_layer_meta WHERE scope=?",
                (scope,),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return empty
    if not row:
        return empty
    try:
        ids = json.loads(row[1]) if row[1] else []
    except Exception:
        ids = []
    return {
        "last_edited_by": (row[0] or "").strip(),
        "changed_ids": ids if isinstance(ids, list) else [],
        "changed_summary": row[2] or "",
        "updated_at": row[3] or "",
    }


def board_version(uid, chain_id=None, now=None):
    canon = []
    for item in sorted(items(uid, True, chain_id=chain_id, now=now), key=lambda r: r.get("item_id") or ""):
        canon.append({k: item.get(k) if item.get(k) is not None else "" for k in _HASH_FIELDS})
    raw = json.dumps(canon, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:8]


def project_version(uid, project, chain_id=None):
    """Version hash of project-level data: folder/map/conn rows + project_map skeleton + project profile rules."""
    proj = (project or "inbox").strip().lower()
    canon = []
    for item in sorted(items(uid, True, chain_id=chain_id), key=lambda r: r.get("item_id") or ""):
        if (item.get("project") or "inbox") != proj:
            continue
        if item.get("kind") in ("folder", "map") or item.get("item_id") == _conn_id(proj) or (item.get("item_id") or "").startswith(_conn_id(proj) + "_"):
            canon.append({k: item.get(k) if item.get(k) is not None else "" for k in _HASH_FIELDS})
    sk = ""
    try:
        from app import project_map as _pm
        sk = _pm.skeleton_uid(uid, proj) or ""
    except Exception:
        sk = ""
    pl = []
    try:
        from app import profile as _pf
        pl = _pf.project_lines(uid, proj) or []
    except Exception:
        pl = []
    raw = json.dumps({"items": canon, "skeleton": sk, "rules": pl}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:8]


def _sess_load(uid, session_id, chain_id=None):
    empty = {"active_project": "", "board_h": "", "turn_n": 0, "seen": 0, "layer_shown": 0, "pinned": 0, "layer_base": 0, "proj_h": ""}
    try:
        skey = _sess_key(uid, session_id, chain_id=chain_id)
        c = _conn(uid)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(board_sess)")}
            fields = ["active_project", "board_h", "turn_n", "seen"]
            for opt in ("layer_shown", "pinned", "layer_base", "proj_h"):
                if opt in cols:
                    fields.append(opt)
            row = c.execute(
                "SELECT " + ", ".join(fields) + " FROM board_sess WHERE session=?",
                (skey,),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return empty
    if not row:
        return empty
    idx = {name: i for i, name in enumerate(fields)}
    return {
        "active_project": row[0] or "",
        "board_h": row[1] or "",
        "turn_n": int(row[2] or 0),
        "seen": int(row[3] or 0),
        "layer_shown": int(row[idx["layer_shown"]] or 0) if "layer_shown" in idx else 0,
        "pinned": int(row[idx["pinned"]] or 0) if "pinned" in idx else 0,
        "layer_base": int(row[idx["layer_base"]] or 0) if "layer_base" in idx else 0,
        "proj_h": (row[idx["proj_h"]] or "") if "proj_h" in idx else "",
    }


def _sess_save(uid, session_id, project, version, turn_n, seen, layer_shown=0, pinned=None, layer_base=None, proj_h=None, chain_id=None):
    skey = _sess_key(uid, session_id, chain_id=chain_id)
    prev = _sess_load(uid, session_id, chain_id=chain_id)
    pin_v = int(prev.get("pinned") or 0) if pinned is None else (1 if pinned else 0)
    base_v = int(prev.get("layer_base") or 0) if layer_base is None else int(layer_base or 0)
    proj_v = (prev.get("proj_h") or "") if proj_h is None else (proj_h or "")
    c = _conn(uid)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(board_sess)")}
        if "proj_h" in cols and "layer_base" in cols:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen, layer_shown, pinned, layer_base, proj_h) VALUES (?,?,?,?,?,?,?,?,?)",
                (skey, project or "", version or "", int(turn_n), int(seen), int(layer_shown or 0), pin_v, base_v, proj_v),
            )
        elif "pinned" in cols:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen, layer_shown, pinned) VALUES (?,?,?,?,?,?,?)",
                (skey, project or "", version or "", int(turn_n), int(seen), int(layer_shown or 0), pin_v),
            )
        elif "layer_shown" in cols:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen, layer_shown) VALUES (?,?,?,?,?,?)",
                (skey, project or "", version or "", int(turn_n), int(seen), int(layer_shown or 0)),
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen) VALUES (?,?,?,?,?)",
                (skey, project or "", version or "", int(turn_n), int(seen)),
            )
        c.commit()
    finally:
        c.close()


def slice_for(uid, session_id, project, compressed=False, compact=False, chain_id=None, actor_id="", now=None):
    fallback = {"active_project": project or "", "board_version": "", "project_folder": project or "", "board_unchanged": True}
    try:
        eff_chain = _norm_chain(chain_id)
        if eff_chain == "session":
            eff_chain = ""
        ver = board_version(uid, chain_id=chain_id, now=now)
        pver = project_version(uid, project, chain_id=chain_id)
        st = _sess_load(uid, session_id, chain_id=eff_chain or None)
        n = int(st["turn_n"]) + 1
        seen = int(st["seen"])
        is_step_one = (not seen) or bool(compressed)
        layer_base = n if is_step_one else int(st.get("layer_base") or st.get("layer_shown") or 1)
        switched = bool(seen) and (st["active_project"] or "") != (project or "")

        caller = (actor_id or session_id or "").strip()
        board_changed = bool(seen) and (st["board_h"] or "") != ver
        bmeta = _get_layer_meta(uid, "board:" + eff_chain) if board_changed else {}
        b_editor = (bmeta.get("last_edited_by") or "").strip()
        same_board_actor = bool(caller and b_editor and caller.lower() == b_editor.lower())
        external_board_change = board_changed and not same_board_actor

        proj_changed = bool(seen) and bool(st.get("proj_h")) and (st.get("proj_h") or "") != pver
        pmeta = _get_layer_meta(uid, "project:" + (project or "inbox") + ":" + eff_chain) if proj_changed else {}
        p_editor = (pmeta.get("last_edited_by") or "").strip()
        same_proj_actor = bool(caller and p_editor and caller.lower() == p_editor.lower())
        external_proj_change = proj_changed and not same_proj_actor

        try:
            from app.turn_layer import cadence_slot
            slot = cadence_slot(n, base_turn=layer_base, step_one=is_step_one)
        except Exception:
            slot = {"profile": is_step_one, "board": is_step_one, "project": is_step_one, "cycle_turn": 0}

        push_board = is_step_one or switched or bool(slot.get("board")) or external_board_change
        push_project = is_step_one or switched or bool(slot.get("project")) or external_proj_change

        last_shown = int(st.get("layer_shown") or 0)
        layer_shown = n if (push_board or push_project) else last_shown
        _sess_save(
            uid, session_id, project, ver, n, 1,
            layer_shown=layer_shown, pinned=st.get("pinned") or 0,
            layer_base=layer_base, proj_h=pver,
            chain_id=eff_chain or None,
        )

        out = {
            "board_version": ver,
            "project_folder": project_folder_line(uid, project, chain_id=chain_id),
            "active_project": project or "",
            "pinned": bool(st.get("pinned")),
        }
        try:
            from app import project_map as _pm
            mline = _pm.turn_indicator_uid(uid, project)
            if mline:
                out["project_map"] = mline
        except Exception:
            pass
        _mcard = active_map_card(uid, project, chain_id=chain_id)
        if _mcard:
            out["project_map_text"] = _mcard

        if push_board:
            out["board_unchanged"] = False
            out["board"] = folder_view(uid, project, compact=compact, chain_id=chain_id, now=now)
            if external_board_change:
                out["board_changed_by"] = b_editor or "other"
                if bmeta.get("changed_ids"):
                    out["board_changed_ids"] = list(bmeta.get("changed_ids") or [])
                if bmeta.get("changed_summary"):
                    out["board_changed_summary"] = bmeta.get("changed_summary")
        else:
            out["board_unchanged"] = True

        if push_project:
            if not push_board:
                out["project_view"] = folder_view(uid, project, compact=compact, chain_id=chain_id, now=now)
            try:
                from app import profile as _pf
                pl = _pf.project_lines(uid, project or "")
                if pl:
                    out["project_profile"] = pl
            except Exception:
                pass
            try:
                from app import project_map as _pm
                sk = _pm.skeleton_uid(uid, project or "inbox")
                if sk:
                    out["project_map_skeleton"] = sk
            except Exception:
                pass
            if external_proj_change:
                out["project_changed_by"] = p_editor or "other"
                if pmeta.get("changed_ids"):
                    out["project_changed_ids"] = list(pmeta.get("changed_ids") or [])
                if pmeta.get("changed_summary"):
                    out["project_changed_summary"] = pmeta.get("changed_summary")
        try:
            from app.turn_layer import dedup_project_map as _dedup_pm
            _dedup_pm(out)
        except Exception:
            pass
        return out
    except Exception:
        return fallback


def apply_turn(uid, user_message="", search_as="", note="-", draft="", answer="", source="",
               session_id="s", msg_ref="", actor_id="", implicit=False, has_agents=False,
               chain_id="", key_id="", author_kind="agent", event_id="",
               compressed=False, context_state="", ok_saved=True):
    """Turn contract used by tests and by the MCP/REST paint path."""
    saving = bool((draft or answer or "").strip())
    ch_opt = None if _norm_chain(chain_id) in ("", "session") else _norm_chain(chain_id)
    blocked = gate_note(
        uid, note, saving=saving, source=source, implicit=implicit, has_agents=has_agents,
        actor_id=actor_id, user_message=user_message, search_as=search_as, session_id=session_id,
        chain_id=chain_id,
    )
    if blocked:
        return blocked
    note_n = coerce_note(note, source)
    st = _sess_load(uid, session_id, chain_id=ch_opt)
    project = detect_project(uid, user_message, search_as, note_n, session_project(uid, session_id, chain_id=ch_opt), pinned=bool(st.get("pinned")), chain_id=ch_opt)
    wrote = None
    note_op = parse_note(note_n).get("op")
    if ok_saved and (saving or note_op not in ("noop", "", None)):
        wrote = commit_note(
            uid, note_n, actor_id=actor_id, event_id=event_id, session_id=session_id, msg_ref=msg_ref,
            user_message=user_message, search_as=search_as, chain_id=chain_id, key_id=key_id,
            author_kind=author_kind, source=source,
        )
        if isinstance(wrote, dict) and wrote.get("error"):
            return _block(wrote["error"])
        if isinstance(wrote, dict) and wrote.get("project"):
            project = wrote["project"]
    fields = slice_for(
        uid, session_id, project,
        compressed=bool(compressed) or str(context_state or "").lower() in ("compressed", "compacted", "reset"),
        chain_id=ch_opt,
        actor_id=actor_id or "",
    )
    if wrote:
        fields["note_result"] = wrote
    fields["verdict"] = "pass"
    fields["saved"] = bool(ok_saved)
    fields["seal"] = "issued" if ok_saved else None
    return fields


def paint_turn(payload, uid, note="-", user_message="", search_as="", session_id="s", msg_ref="",
               actor_id="", implicit=False, has_agents=False, chain_id="", key_id="", author_kind="agent",
               source="", compressed=False, context_state="", event_id="", draft="", answer="", compact=False,
               map_update=""):
    """Attach the board slice after a turn response. A blocked note is left untouched."""
    if not isinstance(payload, dict) or not uid or payload.get("board_note_blocked"):
        return payload
    if not shelf_exists(uid):
        return payload
    saving = bool((draft or answer or "").strip())
    saved = payload.get("saved") is True
    mode = str(payload.get("mode") or "")
    context = mode == "context" or mode.startswith("context+")
    if not saved and not context:
        return payload
    try:
        ch_opt = None if _norm_chain(chain_id) in ("", "session") else _norm_chain(chain_id)
        note_op = parse_note(coerce_note(note, source)).get("op")
        if (saved and saving) or (context and note_op not in ("noop", "", None)):
            _cap_blk = gate_note(
                uid, note, saving=saving, source=source, implicit=implicit, has_agents=has_agents,
                actor_id=actor_id, user_message=user_message, search_as=search_as,
                session_id=session_id, chain_id=chain_id,
            )
            if isinstance(_cap_blk, dict) and _cap_blk.get("code") == "NOTE_CAP":
                payload["board_note_warning"] = (
                    str(_cap_blk.get("reason") or "folder note cap reached")
                    + " | Organize inbox into project folders via board(action='move', ...) or close/merge stale notes."
                )
            else:
                wrote = commit_note(
                    uid, note, actor_id=actor_id, event_id=event_id or payload.get("event_id") or "",
                    session_id=session_id, msg_ref=msg_ref, user_message=user_message, search_as=search_as,
                    chain_id=chain_id, key_id=key_id, author_kind=author_kind, source=source,
                )
                if isinstance(wrote, dict) and wrote.get("error"):
                    payload["board_error"] = wrote["error"]
        note_n = coerce_note(note, source)
        st = _sess_load(uid, session_id, chain_id=ch_opt)
        project = detect_project(uid, user_message, search_as, note_n, session_project(uid, session_id, chain_id=ch_opt), pinned=bool(st.get("pinned")), chain_id=ch_opt)
        if str(map_update or "").strip():
            _mu = update_project_map(uid, project, str(map_update).strip(), actor_id=actor_id, chain_id=ch_opt or "")
            if _mu:
                payload["map_updated"] = _mu
        payload.update(slice_for(
            uid, session_id, project,
            compressed=bool(compressed) or str(context_state or "").lower() in ("compressed", "compacted", "reset"),
            compact=bool(compact) or bool(payload.get("compact")),
            chain_id=ch_opt,
            actor_id=actor_id or "",
        ))
        try:
            from app.turn_layer import polish_json as _polish_turn
            _polish_turn(payload)
        except Exception:
            pass
        _sd = payload.get("summary_due")
        if isinstance(_sd, dict) and (_sd.get("l1") or _sd.get("l2")):
            _mcard = payload.get("project_map_text") or active_map_card(uid, project, chain_id=ch_opt)
            _sd = dict(_sd)
            _sd["map_review"] = {
                "map_id": (_mcard or {}).get("id") or _map_id(project or "inbox"),
                "project": project or "inbox",
                "text": (_mcard or {}).get("text") or "",
                "hint": "Review project map; pass map_update='...' in turn if phase/entrypoints/rules/blockers changed (omit if unchanged).",
            }
            payload["summary_due"] = _sd
    except Exception as exc:
        print("[board] paint skipped: %s" % type(exc).__name__, flush=True)
    try:   # T93-ORIENT: own status from 'waiting:' note, one-line alert about a neighbour agent
        from app import workdesk as _wd
        if _wd.enabled() and actor_id and not implicit:
            _p = parse_note(coerce_note(note, source))
            if _p.get("op") == "waiting":
                _wd.set_agent_status(uid, actor_id, "waiting", _p.get("text") or "")
            else:
                _wd.set_agent_status(uid, actor_id, "active")
            _al = _wd.agents_alert(uid, actor_id, chain_id)
            if _al:
                payload["agents_alert"] = _al
    except Exception:
        pass
    return payload
