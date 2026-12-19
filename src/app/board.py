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
STATUSES = ("todo", "doing", "blocked", "done", "cancelled", "parked")
OPEN = ("todo", "doing", "blocked")
_CLOSED = ("done", "parked", "cancelled")
_OLD_STATUS = {"open": "todo", "in_progress": "doing", "closed": "done", "": "todo"}
ACTIONS = ("add", "add_subtask", "update", "start", "block", "done", "cancel", "park", "reopen", "remove", "important", "unimportant", "claim", "release", "pin", "unpin", "merge")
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
ALIASES = {"edit": "update", "progress": "start", "undo": "reopen", "subtask": "add_subtask", "close": "done"}
HINT = ('Board: board_act(action=add|add_subtask|update|start|block|done|park|reopen|remove, item_id, title, text, '
        'priority=1..3, parent_id, waiting_for, result). done needs result=<what was achieved>. Secrets only as [vault:name]. '
        'Recovery tasks cite access:<id>. Closing or removing a task does not remove the access registry.')
_COLS = {"priority": "INTEGER DEFAULT 2", "parent_id": "TEXT DEFAULT ''", "waiting_for": "TEXT DEFAULT ''",
         "result": "TEXT DEFAULT ''", "result_event": "TEXT DEFAULT ''", "created_at": "TEXT DEFAULT ''",
         "created_by": "TEXT DEFAULT ''", "claimed_by": "TEXT DEFAULT ''", "lease_until": "TEXT DEFAULT ''",
         "rev": "INTEGER DEFAULT 0", "project": "TEXT DEFAULT 'inbox'", "pinned": "INTEGER DEFAULT 0",
         "closed_by": "TEXT DEFAULT ''", "closed_at": "TEXT DEFAULT ''"}
FIELDS = ("item_id", "kind", "title", "body", "status", "updated_at", "important", "priority", "parent_id",
          "waiting_for", "result", "result_event", "created_by", "claimed_by", "lease_until", "rev", "created_at",
          "project", "pinned", "closed_by", "closed_at")
_HASH_FIELDS = ("item_id", "kind", "project", "status", "priority", "pinned", "title", "body", "waiting_for",
                "created_by", "created_at", "closed_by", "closed_at", "result")


def _conn(uid):
    c = _sh.connect(uid)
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


def for_line(rows, chain_id):
    """Drive folder cards are per memory line. A missing chain sees none of them."""
    out = []
    mark = "chain:" + (chain_id or "") + "\n"
    for item in rows or []:
        if str(item.get("item_id") or "").startswith("drv_"):
            if chain_id and (item.get("body") or "").startswith(mark):
                out.append(item)
            continue
        out.append(item)
    return out


def items(uid, include_closed=False):
    c = _conn(uid)
    try:
        rows = c.execute("SELECT " + ", ".join(FIELDS) + " FROM board_items WHERE removed=0 ORDER BY coalesce(priority,2), important DESC, item_id").fetchall()
    finally:
        c.close()
    out = [dict(zip(FIELDS, r)) for r in rows]
    for i in out:
        if i["kind"] == "task":
            i["status"] = _status(i["status"])
    return out if include_closed else [i for i in out if i["status"] not in _CLOSED]


def history(uid, limit=30):
    c = _conn(uid)
    try:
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
        session_id="", override=False, pin=None):
    action = (action or "add").lower().strip()
    key = re.sub(r"[^A-Za-z0-9_.:-]", "", key or "")[:120]
    action = ALIASES.get(action, action)
    if action not in ACTIONS:
        raise ValueError("action must be one of: " + "|".join(ACTIONS) + " (old: edit, progress, undo also work)")
    item_id = re.sub(r"[^A-Za-z0-9_.-]", "", item_id or "")[:40]
    parent_id = re.sub(r"[^A-Za-z0-9_.-]", "", parent_id or "")[:40]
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
    c = _conn(uid)
    out = {}
    try:
        try:
            from app.room.claims import expire_tasks
            expire_tasks(c)
        except Exception as _lex:
            print(f"[room] lease expire skipped: {type(_lex).__name__}", flush=True)
        row = c.execute("SELECT kind, title, body, status FROM board_items WHERE item_id=? AND removed=0", (item_id,)).fetchone() if item_id else None
        if action == "update" and not row:
            action = "add"
        if row and action in ("done", "park", "remove", "cancel") and _row_pinned(c, item_id):
            raise ValueError("pinned SKV rule (constitution): this item is never closed, parked or removed")
        if action == "add_subtask":
            if not parent_id or not c.execute("SELECT 1 FROM board_items WHERE item_id=? AND removed=0", (parent_id,)).fetchone():
                raise ValueError("add_subtask needs parent_id of an existing item")
        if parent_id and parent_id == item_id:
            raise ValueError("parent_id cannot be the item itself")
        if action in ("add", "add_subtask") and key:
            try: c.execute("ALTER TABLE board_items ADD COLUMN idem_key TEXT")
            except Exception: pass
            _k = c.execute("SELECT item_id FROM board_items WHERE idem_key=? AND removed=0", (key,)).fetchone()
            if _k:
                return {"id": _k[0], "action": action, "idempotent": True, "note": "an item with this key already exists; nothing added"}
        if action in ("pin", "unpin"):
            slug = _clean_project(project) or _project_of(c, item_id) or session_project(uid, session_id) or "inbox"
            want = False if action == "unpin" else True
            if pin is False:
                want = False
            elif pin is True:
                want = True
            return pin_project(uid, session_id or "s", slug, pin=want)
        if action == "merge":
            if not item_id:
                raise ValueError("merge needs item_id of an existing note")
            return merge_note(uid, item_id, text or result, actor_id=actor_id)
        if action in ("add", "add_subtask"):
            if not (title or text) and kind != "folder":
                raise ValueError("add needs title or text")
            kind = kind if kind in KINDS else ("task" if (action == "add_subtask" or re.match(r"^T\d", item_id) or not item_id) else "note")
            proj = _clean_project(project) or _project_of(c, parent_id) or "inbox"
            pin = 1 if kind in ("folder", "map") else 0
            if kind == "folder":
                if not _SLUG_RE.match(proj):
                    raise ValueError("folder needs project slug ^[a-z0-9_-]{1,24}$")
                item_id = _folder_id(proj)
                got = c.execute("SELECT item_id FROM board_items WHERE item_id=? AND removed=0", (item_id,)).fetchone()
                if got:
                    return {"id": got[0], "action": action, "idempotent": True, "note": "folder already exists"}
                title = title or proj
                text = text or title
            title, text = _strip_by(title), _strip_by(text)
            if kind == "task" and not override:
                n_open = _count_open_tasks(c, proj)
                if n_open >= BOARD_OPEN_TASK_CAP:
                    oldest = _oldest_open_task_ids(c, proj, 5)
                    raise ValueError(
                        "one in, one out: folder %s already has %d open tasks (cap %d); close or archive one first. oldest: %s"
                        % (proj, n_open, BOARD_OPEN_TASK_CAP, ", ".join(oldest))
                    )
            if kind == "note" and not pin:
                dup = _dup_note(c, proj, (title or "") + " " + (text or ""))
                if dup:
                    return {"id": dup, "action": action, "idempotent": True, "existing_id": dup, "note": "open note in this folder already says this"}
                if _count_open_notes(c, proj) >= MAX_OPEN_NOTES_PER_FOLDER:
                    raise ValueError(_note_cap_hint(c, proj, (title or "") + " " + (text or "")))
            if not item_id:
                n = c.execute("SELECT count(*) FROM board_items").fetchone()[0] + 1
                item_id = ("T%02d" % n) if kind == "task" else (kind[0] + "_" + uuid.uuid4().hex[:6])
                while c.execute("SELECT 1 FROM board_items WHERE item_id=?", (item_id,)).fetchone():
                    n += 1; item_id = ("T%02d" % n) if kind == "task" else (kind[0] + "_" + uuid.uuid4().hex[:6])
            st = _status(status) if status in STATUSES + tuple(_OLD_STATUS) and status else ("todo" if kind == "task" else "")
            if waiting_for and kind == "task" and not status:
                st = "blocked"
            stamp = _stamp_now()
            c.execute("INSERT OR REPLACE INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, priority, parent_id, waiting_for, result, result_event, created_at, project, pinned, created_by) "
                      "VALUES (?,?,?,?,?,datetime('now'),0,?,?,?,?,'','',?,?,?,?)",
                      (item_id, kind, title or text[:80], text if title else "", st, 1 if priority == 1 else 0, priority or 2, parent_id, waiting_for, stamp, proj, pin, actor_id or ""))
            if key:
                c.execute("UPDATE board_items SET idem_key=? WHERE item_id=?", (key, item_id))
            if actor_id:
                c.execute("UPDATE board_items SET created_by=? WHERE item_id=?", (actor_id, item_id))
            if kind == "folder":
                _ensure_conn(c, proj)
                if proj != "skv":
                    _ensure_map_stub(c, proj)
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
                n_open = _count_open_tasks(c, tproj)
                if n_open >= BOARD_OPEN_TASK_CAP:
                    oldest = _oldest_open_task_ids(c, tproj, 5)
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
    if cur:
        r["item"] = {k: v for k, v in zip(FIELDS, cur) if v not in (None, "") and k not in ("important",)}
    return r


def _line(i, body=200):
    st = f" [{i['status']}]" if i.get("status") else ""
    pr = " !" if (i.get("priority") or 2) == 1 else (" (low)" if i.get("priority") == 3 else "")
    wf = f" waiting_for={i['waiting_for']}" if i.get("waiting_for") else ""
    par = f" ⤷{i['parent_id']}" if i.get("parent_id") else ""
    b = (i.get("body") or "").replace("\n", " ")
    return f"- {i['item_id']}{pr}{st}{par}{wf} {i['title']}" + (f": {b[:body]}" if b and body else "")


def render(uid, tokens=500, chain_id=None):
    allit = for_line(items(uid, include_closed=True), chain_id)
    access_text = _access_text(uid, chain_id)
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


def relevant(uid, message="", answer="", n=3):
    """Up to n open tasks relevant to the message (+ answer).

    Does not hint "looks done" from the answer text. A commit subject that
    names the item is the only close hint, and that lives in turn_pack.
    """
    op = [i for i in items(uid) if i["kind"] == "task" and i["status"] in OPEN]
    st = stale(uid)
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


def stale(uid, n=3):
    """Reminder only: doing/blocked not updated >24h, todo >7 days. Oldest first, up to n."""
    import datetime as _dt
    now = _dt.datetime.utcnow()
    out = []
    for i in items(uid):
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
    op = [i for i in items(uid) if i["kind"] == "task"]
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
    st = stale(uid)
    if st:
        lines.append("STALE (" + STALE_HINT + "): " + "; ".join(f"{x['id']} {x['status']} {x['idle_h']}h idle" for x in st))
    extra = [i for i in items(uid) if i.get("kind") in ("folder", "map", "note", "resource")]
    if extra:
        lines.append("BOARD:")
        lines += [_line(i, 120) for i in extra[:24]]
    text = "\n".join(lines)
    access_text = _access_text(uid, chain_id)
    if access_text:
        text = (text + "\n" + access_text) if text else access_text
    return {"doing": [i["item_id"] for i in doing], "waiting": [i["item_id"] for i in wait], "board_stale": st, "text": text}


def for_recall(uid, session, cfg, force=False):
    if not cfg.get("board_enabled", True):
        return ""
    every = int(cfg.get("board_every", 10) or 10)
    text = render(uid, int(cfg.get("board_tokens", 500) or 500))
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


def _insert_pin(c, item_id, kind, title, body, project):
    row = c.execute("SELECT removed FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    if row:
        if row[0]:
            c.execute("UPDATE board_items SET removed=0, pinned=1 WHERE item_id=?", (item_id,))
        return
    stamp = _stamp_now()
    c.execute(
        "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, priority, parent_id, project, pinned, created_at) "
        "VALUES (?,?,?,?, '', ?, 0, 0, 2, '', ?, 1, ?)",
        (item_id, kind, title, body, stamp, project, stamp),
    )


def _ensure_folder_row(c, slug, title, body):
    _insert_pin(c, _folder_id(slug), "folder", title, body, slug)


def _ensure_conn(c, slug):
    _insert_pin(c, _conn_id(slug), "note", "подключения", "подключения: имена сервисов и кто ими владеет", slug)


def _ensure_map_stub(c, slug):
    _insert_pin(
        c, _map_id(slug), "map", slug + " map",
        "цель, части, где файлы, кто что делает, сервисы, решения", slug,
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
    c.execute("CREATE TABLE IF NOT EXISTS board_sess (session TEXT PRIMARY KEY, active_project TEXT DEFAULT '', board_h TEXT DEFAULT '', turn_n INTEGER DEFAULT 0, seen INTEGER DEFAULT 0, layer_shown INTEGER DEFAULT 0, pinned INTEGER DEFAULT 0)")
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
    try:
        c.execute("CREATE INDEX IF NOT EXISTS ix_board_proj_st ON board_items(removed, project, status)")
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


def _open_notes(c, project):
    rows = c.execute(
        "SELECT item_id, title, body FROM board_items WHERE removed=0 AND kind='note' AND coalesce(pinned,0)=0 "
        "AND coalesce(project,'inbox')=? AND lower(coalesce(status,'')) NOT IN ('done','parked','cancelled')",
        (project or "inbox",),
    ).fetchall()
    return rows


def _count_open_notes(c, project):
    return len(_open_notes(c, project))


def _open_tasks(c, project):
    return c.execute(
        "SELECT item_id, created_at FROM board_items WHERE removed=0 AND kind='task' "
        "AND coalesce(project,'inbox')=? AND lower(coalesce(status,'')) IN ('todo','doing','blocked','open','in_progress') "
        "ORDER BY coalesce(created_at,''), item_id",
        (project or "inbox",),
    ).fetchall()


def _count_open_tasks(c, project):
    return len(_open_tasks(c, project))


def _oldest_open_task_ids(c, project, n=5):
    return [r[0] for r in _open_tasks(c, project)[: max(1, min(int(n), 8))]]


def _note_cap_hint(c, project, text=""):
    merge_id = _suggest_merge_id(c, project, text)
    extra = " merge into %s" % merge_id if merge_id else ""
    return (
        "В папке %s уже 10 открытых заметок:%s; сначала закрой устаревшую (done/cancel <ID>: ...) "
        "или обнови существующую (update <ID>: ...) или merge into <ID>"
        % (project, extra)
    )


def _suggest_merge_id(c, project, text=""):
    rows = _open_notes(c, project)
    if not rows:
        return ""
    best_id, best = rows[0][0], -1.0
    for item_id, title, body in rows:
        score = _jaccard(text, (title or "") + " " + (body or ""))
        if score > best:
            best, best_id = score, item_id
    return best_id


def merge_note(uid, item_id, text, actor_id=""):
    item_id = re.sub(r"[^A-Za-z0-9_.-]", "", item_id or "")[:40]
    extra = _strip_by(text or "")
    if not item_id:
        raise ValueError("merge needs item_id")
    if len(extra) < 3:
        raise ValueError("merge needs text of at least 3 characters")
    c = _conn(uid)
    try:
        row = c.execute(
            "SELECT kind, body, status FROM board_items WHERE item_id=? AND removed=0",
            (item_id,),
        ).fetchone()
        if not row:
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
        c.commit()
        cur = c.execute("SELECT " + ", ".join(FIELDS) + " FROM board_items WHERE item_id=?", (item_id,)).fetchone()
    finally:
        c.close()
    return {"id": item_id, "action": "merge", "item": dict(zip(FIELDS, cur)) if cur else {}}


def pin_project(uid, session_id, project, pin=True):
    slug = _clean_project(project)
    if pin and slug and not _folder_exists(uid, slug):
        raise ValueError("no folder %s" % slug)
    st = _sess_load(uid, session_id)
    target = slug or st.get("active_project") or "inbox"
    if pin:
        _sess_save(
            uid, session_id, target,
            st.get("board_h") or "", st.get("turn_n") or 0, st.get("seen") or 0,
            layer_shown=st.get("layer_shown") or 0, pinned=1,
        )
        return {"action": "pin", "project": target, "pinned": True}
    _sess_save(
        uid, session_id, target,
        st.get("board_h") or "", st.get("turn_n") or 0, st.get("seen") or 0,
        layer_shown=st.get("layer_shown") or 0, pinned=0,
    )
    return {"action": "unpin", "project": target, "pinned": False}


def _dup_note(c, project, text):
    for item_id, title, body in _open_notes(c, project):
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


def _folder_exists(uid, slug):
    slug = _clean_project(slug)
    if not slug:
        return False
    c = _conn(uid)
    try:
        return bool(c.execute("SELECT 1 FROM board_items WHERE item_id=? AND removed=0", (_folder_id(slug),)).fetchone())
    finally:
        c.close()


def _exists(uid, item_id):
    c = _conn(uid)
    try:
        return bool(c.execute("SELECT 1 FROM board_items WHERE item_id=? AND removed=0", (item_id,)).fetchone())
    finally:
        c.close()


def _pinned_id(uid, item_id):
    if item_id == PIN_TURN_ID:
        return True
    c = _conn(uid)
    try:
        return _row_pinned(c, item_id)
    finally:
        c.close()


def _similar_ids(uid, project, needle):
    rows = [i for i in items(uid) if (i.get("project") or "inbox") == (project or "inbox")]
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


def _trigger_project(uid, blob):
    low = (blob or "").lower()
    tables = {}
    for item in items(uid, True):
        if item.get("kind") != "folder":
            continue
        slug = item.get("project") or ""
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
        if path_hit >= 1 or key_hit >= 2:
            best.append((path_hit * 10 + key_hit, slug))
    if not best:
        return ""
    best.sort(reverse=True)
    if len(best) > 1 and best[0][0] == best[1][0]:
        return ""
    return best[0][1]


def _mentioned_project(uid, blob):
    if not blob:
        return ""
    hits = []
    for item in items(uid, True):
        iid = item.get("item_id") or ""
        if len(iid) < 2:
            continue
        if re.search(r"(?<![A-Za-z0-9_])" + re.escape(iid) + r"(?![A-Za-z0-9_])", blob):
            hits.append(item)
    if not hits:
        return ""
    hits.sort(key=lambda i: -len(i["item_id"]))
    return hits[0].get("project") or "inbox"


def session_project(uid, session_id):
    try:
        c = _conn(uid)
        try:
            row = c.execute("SELECT active_project FROM board_sess WHERE session=?", (session_id or "",)).fetchone()
        finally:
            c.close()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def detect_project(uid, message, search_as, note, prev_project, pinned=False):
    parsed = note if isinstance(note, dict) else parse_note(coerce_note(note, ""))
    if parsed.get("op") == "switch" and _folder_exists(uid, parsed.get("project") or ""):
        return parsed["project"]
    if parsed.get("op") == "pin" and parsed.get("project") and _folder_exists(uid, parsed.get("project") or ""):
        return parsed["project"]
    blob_sa = _as_text(search_as)
    tag = re.search(r"\[project:([a-z0-9_-]{1,24})\]", (blob_sa or "") + " " + (message or ""), re.I)
    if tag and _folder_exists(uid, tag.group(1).lower()):
        return tag.group(1).lower()
    if pinned and prev_project and _folder_exists(uid, prev_project):
        return prev_project
    note_text = note if isinstance(note, str) else ""
    mentioned = _mentioned_project(uid, " ".join([message or "", blob_sa or "", note_text]))
    if mentioned:
        return mentioned
    guess = _trigger_project(uid, (message or "") + " " + (blob_sa or ""))
    if guess:
        return guess
    if prev_project and _folder_exists(uid, prev_project):
        return prev_project
    return "inbox"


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


def gate_note(uid, note, saving=False, source="", implicit=False, has_agents=False, actor_id="", user_message="", search_as="", session_id=""):
    """None when the note may be saved. A revise dict when the turn must not be saved."""
    note = coerce_note(note, source)
    parsed = parse_note(note)
    if parsed["op"] == "noop":
        return None
    # A single-call turn applies the note before the answer exists. saving stays
    # in the signature so older callers still pass it.
    if parsed["op"] in ("empty", "boiler", "short"):
        return _block(parsed.get("reason") or "note was refused")
    prev = session_project(uid, session_id)
    st = _sess_load(uid, session_id)
    project = detect_project(uid, user_message, search_as, note, prev, pinned=bool(st.get("pinned")))
    mutating = parsed["op"] != "noop"
    if mutating and has_agents and (implicit or not (actor_id or "").strip()):
        return _block("IDENTIFY_REQUIRED", code="IDENTIFY_REQUIRED")
    if parsed["op"] == "switch" and not _folder_exists(uid, parsed.get("project") or ""):
        return _block("no folder %s; create it with board_act action=add kind=folder" % (parsed.get("project") or ""))
    if parsed["op"] == "pin" and parsed.get("project") and not _folder_exists(uid, parsed.get("project") or ""):
        return _block("no folder %s; create it with board_act action=add kind=folder" % (parsed.get("project") or ""))
    if parsed["op"] in ("done", "cancel", "update", "merge"):
        if not _exists(uid, parsed["id"]):
            near = _similar_ids(uid, project, parsed["id"])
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
            if _count_open_notes(c, target) >= MAX_OPEN_NOTES_PER_FOLDER and not _dup_note(c, target, parsed.get("text") or ""):
                return _block(_note_cap_hint(c, target, parsed.get("text") or ""))
        finally:
            c.close()
    return None


def _touch_updated(c, item_id):
    c.execute("UPDATE board_items SET updated_at=? WHERE item_id=?", (_stamp_now(), item_id))


def commit_note(uid, note, actor_id="", event_id="", session_id="", msg_ref="", user_message="", search_as="", chain_id="", key_id="", author_kind="agent", source=""):
    note = coerce_note(note, source)
    parsed = parse_note(note)
    st = _sess_load(uid, session_id)
    project = detect_project(uid, user_message, search_as, note, session_project(uid, session_id), pinned=bool(st.get("pinned")))
    if parsed["op"] == "switch":
        project = parsed["project"] if _folder_exists(uid, parsed["project"]) else project
        if st.get("pinned") and project:
            pin_project(uid, session_id, project, pin=True)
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
            res = act(uid, "", "add", text, "note", text[:80], key=idem, actor_id=actor_id, event_id=event_id, project=project, chain_id=chain_id, key_id=key_id, author_kind=author_kind)
        elif parsed["op"] == "done":
            res = act(uid, parsed["id"], "done", result=text, actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind)
        elif parsed["op"] == "cancel":
            res = act(uid, parsed["id"], "cancel", result=text, actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind)
        elif parsed["op"] == "update":
            res = act(uid, parsed["id"], "update", text=text, actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind)
        elif parsed["op"] == "merge":
            res = merge_note(uid, parsed["id"], text, actor_id=actor_id)
        elif parsed["op"] == "pin":
            slug = parsed.get("project") or project
            res = pin_project(uid, session_id, slug, pin=True)
            project = slug or project
        elif parsed["op"] == "unpin":
            res = pin_project(uid, session_id, project, pin=False)
        elif parsed["op"] == "pmap":
            from app import project_map as _pm
            res = _pm.apply_uid(uid, parsed, project)
            if isinstance(res, dict) and not res.get("ok"):
                return {"project": project, "op": "pmap", "error": res.get("error") or "map command failed"}
        elif parsed["op"] == "map":
            res = act(uid, _map_id(project), "update", text=text[:4000], actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind)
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
            res = act(uid, _conn_id(project), "update", text=text[:500], actor_id=actor_id, event_id=event_id, chain_id=chain_id, key_id=key_id, author_kind=author_kind)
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


def _attr_open(item):
    who = (item.get("created_by") or "").strip()
    bang = " !" if (item.get("priority") or 2) == 1 else ""
    st = item.get("status") or item.get("kind") or ""
    mark = (" +" + who) if who else ""
    ts = _short_ts(item.get("created_at"), True)
    if ts:
        mark += " " + ts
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


def project_folder_line(uid, project):
    rows = [i for i in items(uid, True) if (i.get("project") or "inbox") == project]
    folder = next((i for i in rows if i.get("kind") == "folder"), None)
    title = (folder or {}).get("title") or project
    tasks = [i for i in rows if i.get("kind") == "task" and i.get("status") in OPEN]
    notes = [i for i in rows if i.get("kind") == "note" and not int(i.get("pinned") or 0) and i.get("status") not in _CLOSED]
    line = "%s (%s) | map:%s | open:%d tasks, %d notes" % (project, title, _map_id(project), len(tasks), len(notes))
    if len(line.encode()) > 170:
        line = "%s | map:%s | open:%d tasks, %d notes" % (project, _map_id(project), len(tasks), len(notes))
    return line


def folder_view(uid, project, compact=False):
    rows = [i for i in items(uid, True) if (i.get("project") or "inbox") == project]
    folder = next((i for i in rows if i.get("kind") == "folder"), None)
    mp = next((i for i in rows if i.get("item_id") == _map_id(project)), None)
    conn = next((i for i in rows if i.get("item_id") == _conn_id(project)), None)
    t_cap = 5 if compact else 12
    n_cap = 3 if compact else 5
    c_cap = 2 if compact else 3
    tasks = [i for i in rows if i.get("kind") == "task" and i.get("status") in OPEN][:t_cap]
    notes = [i for i in rows if i.get("kind") in ("note", "resource") and not int(i.get("pinned") or 0) and i.get("status") not in _CLOSED][:n_cap]
    closed_all = [i for i in rows if i.get("status") in ("done", "cancelled")]
    archive_n = len(closed_all)
    closed_all.sort(key=lambda i: i.get("closed_at") or "")
    closed = closed_all[-c_cap:]
    others = []
    seen = set()
    for item in items(uid, True):
        if item.get("kind") != "folder":
            continue
        slug = item.get("project") or ""
        if slug == project or slug in seen:
            continue
        seen.add(slug)
        n_open = sum(1 for i in items(uid) if (i.get("project") or "") == slug and i.get("kind") == "task" and i.get("status") in OPEN)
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
    lines.extend(_attr_open(i) for i in tasks)
    lines.extend(_attr_open(i) for i in notes)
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
    if not compact:
        out["text"] = "\n".join(lines)
    return out


def board_version(uid):
    canon = []
    for item in sorted(items(uid, True), key=lambda r: r.get("item_id") or ""):
        canon.append({k: item.get(k) if item.get(k) is not None else "" for k in _HASH_FIELDS})
    raw = json.dumps(canon, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:8]


def _sess_load(uid, session_id):
    empty = {"active_project": "", "board_h": "", "turn_n": 0, "seen": 0, "layer_shown": 0, "pinned": 0}
    try:
        c = _conn(uid)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(board_sess)")}
            fields = ["active_project", "board_h", "turn_n", "seen"]
            if "layer_shown" in cols:
                fields.append("layer_shown")
            if "pinned" in cols:
                fields.append("pinned")
            row = c.execute(
                "SELECT " + ", ".join(fields) + " FROM board_sess WHERE session=?",
                (session_id or "",),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return empty
    if not row:
        return empty
    shown = 0
    pinned = 0
    idx = {name: i for i, name in enumerate(fields)}
    if "layer_shown" in idx:
        shown = int(row[idx["layer_shown"]] or 0)
    if "pinned" in idx:
        pinned = int(row[idx["pinned"]] or 0)
    return {
        "active_project": row[0] or "",
        "board_h": row[1] or "",
        "turn_n": int(row[2] or 0),
        "seen": int(row[3] or 0),
        "layer_shown": shown,
        "pinned": pinned,
    }


def _sess_save(uid, session_id, project, version, turn_n, seen, layer_shown=0, pinned=None):
    prev = _sess_load(uid, session_id)
    pin_v = int(prev.get("pinned") or 0) if pinned is None else (1 if pinned else 0)
    c = _conn(uid)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(board_sess)")}
        if "pinned" in cols:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen, layer_shown, pinned) VALUES (?,?,?,?,?,?,?)",
                (session_id or "", project or "", version or "", int(turn_n), int(seen), int(layer_shown or 0), pin_v),
            )
        elif "layer_shown" in cols:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen, layer_shown) VALUES (?,?,?,?,?,?)",
                (session_id or "", project or "", version or "", int(turn_n), int(seen), int(layer_shown or 0)),
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO board_sess (session, active_project, board_h, turn_n, seen) VALUES (?,?,?,?,?)",
                (session_id or "", project or "", version or "", int(turn_n), int(seen)),
            )
        c.commit()
    finally:
        c.close()


def slice_for(uid, session_id, project, compressed=False, compact=False):
    fallback = {"active_project": project or "", "board_version": "", "project_folder": project or "", "board_unchanged": True}
    try:
        ver = board_version(uid)
        st = _sess_load(uid, session_id)
        n = int(st["turn_n"]) + 1
        seen = int(st["seen"])
        changed = (st["board_h"] or "") != ver
        switched = bool(seen) and (st["active_project"] or "") != (project or "")
        last_shown = int(st.get("layer_shown") or 0)
        try:
            from app.turn_layer import layers_due
            force = layers_due(n, last_shown or None, step_one=bool(compressed) or not seen)
        except Exception:
            force = (not seen) or bool(compressed) or (last_shown and (n - last_shown) >= 10)
        full = (not seen) or changed or switched or force
        layer_shown = n if full else last_shown
        _sess_save(uid, session_id, project, ver, n, 1, layer_shown=layer_shown, pinned=st.get("pinned") or 0)
        out = {"board_version": ver, "project_folder": project_folder_line(uid, project), "active_project": project or "", "pinned": bool(st.get("pinned"))}
        try:
            from app import project_map as _pm
            mline = _pm.turn_indicator_uid(uid, project)
            if mline:
                out["project_map"] = mline
        except Exception:
            pass
        if full:
            out["board_unchanged"] = False
            out["board"] = folder_view(uid, project, compact=compact)
            try:
                from app import profile as _pf
                pl = _pf.project_lines(uid, project or "")
                if pl:
                    out["project_profile"] = pl
            except Exception:
                pass
        else:
            out["board_unchanged"] = True
        return out
    except Exception:
        return fallback


def apply_turn(uid, user_message="", search_as="", note="-", draft="", answer="", source="",
               session_id="s", msg_ref="", actor_id="", implicit=False, has_agents=False,
               chain_id="", key_id="", author_kind="agent", event_id="",
               compressed=False, context_state="", ok_saved=True):
    """Turn contract used by tests and by the MCP/REST paint path."""
    saving = bool((draft or answer or "").strip())
    blocked = gate_note(
        uid, note, saving=saving, source=source, implicit=implicit, has_agents=has_agents,
        actor_id=actor_id, user_message=user_message, search_as=search_as, session_id=session_id,
    )
    if blocked:
        return blocked
    note_n = coerce_note(note, source)
    st = _sess_load(uid, session_id)
    project = detect_project(uid, user_message, search_as, note_n, session_project(uid, session_id), pinned=bool(st.get("pinned")))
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
    )
    if wrote:
        fields["note_result"] = wrote
    fields["verdict"] = "pass"
    fields["saved"] = bool(ok_saved)
    fields["seal"] = "issued" if ok_saved else None
    return fields


def paint_turn(payload, uid, note="-", user_message="", search_as="", session_id="s", msg_ref="",
               actor_id="", implicit=False, has_agents=False, chain_id="", key_id="", author_kind="agent",
               source="", compressed=False, context_state="", event_id="", draft="", answer="", compact=False):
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
        note_op = parse_note(coerce_note(note, source)).get("op")
        if (saved and saving) or (context and note_op not in ("noop", "", None)):
            wrote = commit_note(
                uid, note, actor_id=actor_id, event_id=event_id or payload.get("event_id") or "",
                session_id=session_id, msg_ref=msg_ref, user_message=user_message, search_as=search_as,
                chain_id=chain_id, key_id=key_id, author_kind=author_kind, source=source,
            )
            if isinstance(wrote, dict) and wrote.get("error"):
                payload["board_error"] = wrote["error"]
        note_n = coerce_note(note, source)
        st = _sess_load(uid, session_id)
        project = detect_project(uid, user_message, search_as, note_n, session_project(uid, session_id), pinned=bool(st.get("pinned")))
        payload.update(slice_for(
            uid, session_id, project,
            compressed=bool(compressed) or str(context_state or "").lower() in ("compressed", "compacted", "reset"),
            compact=bool(compact) or bool(payload.get("compact")),
        ))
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
