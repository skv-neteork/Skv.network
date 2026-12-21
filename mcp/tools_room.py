"""MCP tools moved unchanged from mcp_skv.py."""
from __future__ import annotations

from typing import Any, Optional, Union


def bind(ns):
    """Copy mcp_skv globals these bodies name, without replacing locals."""
    import types as _types
    g = globals()
    codes = []

    def walk(code):
        codes.append(code)
        for c in code.co_consts:
            if isinstance(c, type(code)):
                walk(c)

    for k, v in list(g.items()):
        if k in ("bind", "register"):
            continue
        if isinstance(v, _types.FunctionType) and getattr(v, "__module__", None) == __name__:
            walk(v.__code__)
        elif isinstance(v, type) and getattr(v, "__module__", None) == __name__:
            for attr in v.__dict__.values():
                if isinstance(attr, _types.FunctionType):
                    walk(attr.__code__)
    for v in _RAW.values():
        if isinstance(v, _types.FunctionType):
            walk(v.__code__)
    need = set()
    for code in codes:
        need.update(code.co_names)
    for n in need:
        if n in g or n not in ns:
            continue
        g[n] = ns[n]


def _attach_ident(res: str, ident: Optional[dict]) -> str:
    if not ident or not isinstance(res, str):
        return res
    try:
        o = json.loads(res)
        if isinstance(o, dict):
            if ident.get("agent_token"):
                o["agent_token"] = ident["agent_token"]
            if ident.get("agent_id"):
                o["agent_id"] = ident["agent_id"]
            if ident.get("session_id"):
                o.setdefault("session_id", ident["session_id"])
            o["identified"] = True
            return json.dumps(o, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        pass
    return res


def step_zero(page: int = 1, force: bool = False, agent_token: str = "", session_id: str = "", context_state: str = "normal", light: bool = False, last_msg_ref: str = "", agent_name: str = "", role: str = "", client: str = "") -> str:
    """Step 2 of the start order, after constitution(action=install). Pass agent_name (optional role, client) to identify and receive agent_token, then read PACK888 + constitution pages once.
    PACK888 pages: stable prefix first (constitution, profile, L2, L1, raw), then the fresh tail (open_items and the access counter). Critical marks are CRITICAL: headings inside L2/L1.
    Concatenate the text under each PACK888 line in order. turn on the user message is allowed while pages remain. done=true arrives before the last page. The constitution is inside those pages once, not a second copy.
    The same chat then continues with turn only. Do not call this again on later messages. A rotated key does step_zero once.
    Pass agent_token on later calls. Lost context: light=true (compact one-page refresh), force=true, or turn(context_state=lost)."""
    ident_meta: Optional[dict] = None
    if (agent_name or "").strip():
        _id_fn = _RAW.get("identify") or identify
        _id_raw = _id_fn(name=agent_name.strip(), role=role or "", client_hint=client or "", session_id=session_id or "")
        try:
            _id_obj = json.loads(_id_raw) if isinstance(_id_raw, str) else {}
        except Exception:
            _id_obj = {}
        if isinstance(_id_obj, dict) and _id_obj.get("ok") is False:
            return _id_raw
        if isinstance(_id_obj, dict):
            ident_meta = _id_obj
            if _id_obj.get("agent_token"):
                agent_token = str(_id_obj["agent_token"])
            if _id_obj.get("session_id") and not session_id:
                session_id = str(_id_obj["session_id"])
    if not _room_local():
        return _attach_ident(_step_zero_remote(page, force, agent_token, session_id, context_state, light=bool(light), last_msg_ref=last_msg_ref), ident_meta)
    if _room_local():
        _stopped = _room_block(agent_token, session_id)
        if _stopped:
            return _attach_ident(_stopped, ident_meta)
    _g = _not_installed_reply("step_zero")
    if _g: return _attach_ident(_g, ident_meta)
    if light:
        _sz_seen_mark()
        _room_src()
        from app.step_zero_light import build_light_pack
        from app.room.bridge import mark_pack_seen, open_account
        who, info = _tr().get("room_who"), _tr().get("room_info")
        key_id = (info or {}).get("key_id") or ""
        actor_id = (who or {}).get("actor_id") if isinstance(who, dict) else ""
        conn = None
        try:
            if isinstance(info, dict) and info.get("user_id"):
                conn = open_account(info)
            else:
                from app import shelves as _sh
                uid = USER or _caller_id()
                if uid:
                    conn = _sh.connect(uid)
            out = build_light_pack(conn, key_id=key_id, actor_id=actor_id or "", uid=((info or {}).get("user_id") if isinstance(info, dict) else "") or USER or "", chain_id=((info or {}).get("chain_id") if isinstance(info, dict) else "") or "", last_msg_ref=last_msg_ref or "")
            if conn is not None and isinstance(who, dict) and not who.get("implicit") and who.get("ok") and key_id and actor_id:
                mark_pack_seen(conn, key_id, actor_id, session_id or "mcp")
        finally:
            if conn is not None:
                conn.close()
        return _attach_ident(_dumps_step_zero({
            "light": True, "page": 1, "pages": 1, "done": True, "next_page": None,
            "next": out.get("next") or "", "text": out.get("text") or "",
            "profile_version": out.get("profile_version") or "",
            "prev_profile_version": out.get("prev_profile_version") or "",
            "constitution_version": out.get("constitution_version") or "",
        }), ident_meta)
    page = int(page or 1)
    if page == 1:
        _DIET.session_reset(COMPACT_DB, _caller_id() or "env")   # new session: the next turn is a full one
        _sz_seen_mark()   # key seen: its first turn needs no auto step_zero
    t = _tr(); c = t.get("sz_pages")
    if page > 1 and c and _time.time() - c[0] < 900:
        pages = c[1]   # same page set as page 1: no renumbering between calls
    else:
        try:
            pages = _step_zero_pages()
        except Exception:
            if _room_local():
                raise
            raise RuntimeError("step_zero pack unavailable")
        t["sz_pages"] = (_time.time(), pages)
    n = len(pages); page = max(1, min(page, n))
    _ch = {}
    if page == 1:
        try:
            p = {"where": "step_zero"}
            if USER: p["user_id"] = USER
            d = _req("GET", "/cube_harvest/due", params=p)
            _ch = {"cube_harvest": d["cube_harvest"]} if isinstance(d, dict) and d.get("cube_harvest") else {}
        except Exception:
            _ch = {}
    _blg = _base_lang() if page == 1 else None
    if _blg:
        _ch = {**_ch, "base_language": _blg, "search_language_rule": _bl_note(_blg)}
    try:
        from app.memory_pack888 import step_zero_next
        nxt = step_zero_next(page, pages)
    except Exception:
        if _room_local():
            raise
        nxt = "done" if page >= n else ("step_zero(page=%d)" % (page + 1))
    from app.t89_rules import step_zero_done as _sz_done
    res = _dumps_step_zero({**_ch, "page": page, "pages": n, "done": _sz_done(page, n), "next_page": (page + 1) if page < n else None,
                   "next": nxt,
                   "text": pages[page - 1]})
    if page != 1:
        return _attach_ident(res, ident_meta)
    res = _t93_orient_page1(res)
    who, info = _tr().get("room_who"), _tr().get("room_info")
    if not isinstance(who, dict) or who.get("implicit") or not who.get("ok") or not info:
        return _attach_ident(res, ident_meta)
    try:
        _room_src()
        from app.room.bridge import mark_pack_seen, open_account
        from app.room.digest import commit_cursor
        from app.room.step_zero import step_zero_package
        conn = open_account(info)
        try:
            pack = step_zero_package(
                conn, who["actor_id"], info.get("key_id") or "", info.get("chain_id") or "",
                who.get("role") or "assistant", session_id or "mcp", context_state or "normal", bool(force),
            )
            if pack.get("while_away"):
                commit_cursor(conn, who["actor_id"], info.get("chain_id") or "", pack.get("proposed_upto"))
            mark_pack_seen(conn, info.get("key_id") or "", who["actor_id"], session_id or "mcp")
        finally:
            conn.close()
        if pack.get("text"):
            o = json.loads(res)
            base = o.get("text") or ""
            room = str(pack.get("text") or "")
            from app.memory_pack888 import STEP_ZERO_MAX_JSON, separate_pack_marks
            o["text"] = separate_pack_marks((room + "\n\n" + base) if room else base)
            o["room_step_zero"] = pack.get("kind")
            o["while_away"] = pack.get("while_away")
            res = _dumps_step_zero(o)
            # The room note is extra. Shorten it so the page stays under the wire cap. Do not cut the pack.
            while len(res) > STEP_ZERO_MAX_JSON and room:
                room = room[: max(0, len(room) - 400)]
                o["text"] = separate_pack_marks((room + "\n…\n\n" + base) if room else base)
                res = _dumps_step_zero(o)
    except Exception as exc:
        print("[room] step_zero skipped: %s" % type(exc).__name__, flush=True)
    try:
        _t = _tr()
        _repeat = bool(_t.get("sz_completed")) and int(page or 1) == 1
        if _sz_done(page, n):
            _t["sz_completed"] = _time.time()
        if _repeat:
            _who = _t.get("room_who") if isinstance(_t.get("room_who"), dict) else {}
            _conn = None
            try:
                from app.room.bridge import open_account
                _info = _t.get("room_info")
                if isinstance(_info, dict):
                    _conn = open_account(_info)
            except Exception:
                _conn = None
            try:
                from app import turn_diet17 as _d17
                _mini = _d17.load_mini_text(_conn, session_id or "mcp", _who.get("actor_id") or "")
            finally:
                if _conn is not None:
                    _conn.close()
            if _mini:
                _o = json.loads(res)
                _o["mini_step_zero"] = _mini
                _o["reset_signal"] = "step_zero_repeat"
                res = _dumps_step_zero(_o)
                print("[17f-reset] signal=step_zero_repeat", flush=True)
    except Exception:
        pass
    return _attach_ident(res, ident_meta)


def identify(name: str, role: str = "", client_hint: str = "", session_id: str = "") -> str:
    """Step 2 of the start order, after constitution_install. Name this agent, even the only one on a key.
    Short reply: agent_id, agent_token (shown once), session_id, next=step_zero. No nested pages.
    role and client_hint are optional. Then call step_zero(page=1) and read every page, and pass agent_token on every later call.
    The token is never written into memory. The same name is one actor across sessions. A Build window reuses grok-build."""
    if not _room_local():
        return _dumps(_req("POST", "/agent/identify", {
            "name": name, "role": role or "assistant", "client_hint": client_hint or "", "session_id": session_id or "",
        }))
    try:
        _room_src()
        from app.room.bridge import do_identify, lookup_key, open_account
        info = lookup_key(_active_key())
        if not info:
            return _dumps({"ok": False, "error": "API key required"})
        conn = open_account(info)
        try:
            return _dumps(do_identify(info, conn, name, role or "assistant", client_hint or "", session_id or ""))
        finally:
            conn.close()
    except ValueError as exc:
        return _dumps({"ok": False, "error": "BAD_NAME", "hint": str(exc)[:160], "saved": False})
    except Exception as exc:
        print("[room] identify skipped: %s" % type(exc).__name__, flush=True)
        return _dumps({"ok": False, "error": type(exc).__name__})


def file_claim(path: str, base_hash: str = "", task_id: str = "", agent_token: str = "", session_id: str = "") -> str:
    """Claim a relative path before editing it. 409 if another agent holds it. Pair with skv-edit start."""
    if not _room_local():
        return _dumps(_req("POST", "/file_claim", {
            "path": path, "base_hash": base_hash or "", "task_id": task_id or "",
            "agent_token": agent_token or "", "session_id": session_id or "",
        }))
    _stopped = _room_block(agent_token, session_id)
    if _stopped:
        return _stopped
    try:
        _room_src()
        from app.room.bridge import open_account
        from app.room.files import FileConflict, file_claim as _fc
        info = _tr().get("room_info")
        who = _tr().get("room_who") or {}
        if not info or not who.get("ok"):
            return _dumps({"ok": False, "error": "API key required"})
        conn = open_account(info)
        try:
            return _dumps(_fc(conn, info.get("chain_id") or "", path, who["actor_id"], base_hash, task_id, info.get("key_id") or "", session_id=session_id or ""))
        except FileConflict as e:
            return _dumps({"ok": False, "error": "409", "owner": e.owner})
        finally:
            conn.close()
    except Exception as exc:
        print("[room] file_claim skipped: %s" % type(exc).__name__, flush=True)
        return _dumps({"ok": False, "error": type(exc).__name__})


def file_release(path: str, new_hash: str = "", old_hash: str = "", minus: int = 0, plus: int = 0, agent_token: str = "", session_id: str = "") -> str:
    """Release a file claim and record a file_change other agents can see. Pair with skv-edit finish."""
    if not _room_local():
        return _dumps(_req("POST", "/file_release", {
            "path": path, "new_hash": new_hash or "", "old_hash": old_hash or "",
            "minus": int(minus or 0), "plus": int(plus or 0),
            "agent_token": agent_token or "", "session_id": session_id or "",
        }))
    _stopped = _room_block(agent_token, session_id)
    if _stopped:
        return _stopped
    try:
        _room_src()
        from app.room.bridge import open_account
        from app.room.files import FileConflict, file_release as _fr
        info = _tr().get("room_info")
        who = _tr().get("room_who") or {}
        if not info or not who.get("ok"):
            return _dumps({"ok": False, "error": "API key required"})
        conn = open_account(info)
        try:
            return _dumps(_fr(conn, info.get("chain_id") or "", path, who["actor_id"], new_hash, info.get("key_id") or "", session_id=session_id or "", minus=minus, plus=plus, old_hash=old_hash))
        except FileConflict as e:
            return _dumps({"ok": False, "error": "409", "owner": e.owner})
        finally:
            conn.close()
    except Exception as exc:
        print("[room] file_release skipped: %s" % type(exc).__name__, flush=True)
        return _dumps({"ok": False, "error": type(exc).__name__})


def file_check(path: str, current_hash: str = "", base_hash: str = "", agent_token: str = "", session_id: str = "") -> str:
    """Check a claimed file still matches the base hash before writing. Pair with skv-edit check."""
    if not _room_local():
        return _dumps(_req("POST", "/file_check", {
            "path": path, "current_hash": current_hash or base_hash or "", "base_hash": base_hash or "",
            "agent_token": agent_token or "", "session_id": session_id or "",
        }))
    _stopped = _room_block(agent_token, session_id)
    if _stopped:
        return _stopped
    try:
        _room_src()
        from app.room.bridge import open_account
        from app.room.files import file_check as _fk
        info = _tr().get("room_info")
        who = _tr().get("room_who") or {}
        if not info or not who.get("ok"):
            return _dumps({"ok": False, "error": "API key required"})
        conn = open_account(info)
        try:
            return _dumps(_fk(conn, info.get("chain_id") or "", path, current_hash or base_hash or ""))
        finally:
            conn.close()
    except Exception as exc:
        print("[room] file_check skipped: %s" % type(exc).__name__, flush=True)
        return _dumps({"ok": False, "error": type(exc).__name__})


def file_lock(
    action: str = "check",
    path: str = "",
    base_hash: str = "",
    current_hash: str = "",
    new_hash: str = "",
    old_hash: str = "",
    task_id: str = "",
    minus: int = 0,
    plus: int = 0,
    agent_token: str = "",
    session_id: str = "",
) -> str:
    """Unified file lock router for multi-agent edits: action=claim|check|release."""
    act = (action or "").strip().lower()
    fn = lambda name: _RAW.get(name) or globals()[name]
    if act == "claim":
        return fn("file_claim")(
            path=path, base_hash=base_hash, task_id=task_id,
            agent_token=agent_token, session_id=session_id,
        )
    if act == "check":
        return fn("file_check")(
            path=path, current_hash=current_hash, base_hash=base_hash,
            agent_token=agent_token, session_id=session_id,
        )
    if act == "release":
        return fn("file_release")(
            path=path, new_hash=new_hash, old_hash=old_hash,
            minus=minus, plus=plus, agent_token=agent_token, session_id=session_id,
        )
    return _dumps({"ok": False, "error": "unknown file_lock action: %r; use claim|check|release" % act})


_PHASES = [['step_zero'], ['identify', 'file_claim', 'file_release', 'file_check', 'file_lock']]
_cursor = {}
_RAW = {}


def register(mcp):
    """Register this module's tools in the original tools/list order."""
    key = id(mcp)
    i = _cursor.get(key, 0)
    if i >= len(_PHASES):
        return
    _cursor[key] = i + 1
    g = globals()
    for name in _PHASES[i]:
        raw = g[name]
        _RAW.setdefault(name, raw)
        g[name] = mcp.tool()(raw)


