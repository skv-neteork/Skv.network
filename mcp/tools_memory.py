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


def memory_bootstrap(
    recent_messages_json: str = "[]",
    session_id: str = "",
    detail: int = 0,
    page: int = 1,
) -> str:
    """STEP 0 (preferred). POST /session/bootstrap — continuity package on first connect or chain switch.
    Pass recent_messages_json = JSON list of last 2–3 turns [{role,content},...] for lag check.
    Makes both step-zero calls: memory (raw/L1/L2/critical/memory_map + constitution + reminders + lag), then the board (part=board).
    If enabled=false, follow the hint (or call memory_start). MUST call before answering."""
    try:
        msgs = json.loads(recent_messages_json) if recent_messages_json else []
    except Exception:
        msgs = [{"role": "user", "content": str(recent_messages_json)}]
    body = _uid_body({"recent_messages": msgs})
    if session_id:
        body["session_id"] = session_id
    data = _req("POST", "/session/bootstrap", body)
    if isinstance(data, dict) and data.get("enabled") is False:
        # soft fallback pack so agents still get a start
        start = _req("GET", "/memory/start", params={"session_id": session_id or "mcp", "format": "text"})
        const = _req("GET", "/constitution")
        board = _req("GET", "/board")
        return _dumps({
            "ok": True,
            "bootstrap_enabled": False,
            "hint": data.get("hint"),
            "fallback": "memory_start + constitution + board",
            "memory_start": start,
            "constitution": const,
            "board": board,
            "protocol": "Read constitution + memory_map/critical/board before answering. Then memory_consult each turn.",
        }, limit=20000)
    if not isinstance(data, dict) or data.get("ok") is False:
        return _dumps(data)
    if int(detail or 0):
        return _page(json.dumps(data, ensure_ascii=False, indent=1), page, "memory_bootstrap")
    # step zero is two calls: call 1 = memory (above), call 2 = the board
    b = _board_part()
    if b:
        data["board"] = {"text": b.get("text") or "", "open_count": b.get("open_count"), "actions": b.get("actions"),
                         "pages": b.get("pages"), "via": "step zero call 2 of 2 (part=board)"}
    return _compact_bootstrap(data)


def memory_start(session_id: str = "mcp", query: str = "", detail: int = 0, page: int = 1) -> str:
    """One start order, same as initialize: install if needed, identify, step_zero pages, then turn.
    Short reply only. It does not embed step_zero pages or the constitution text."""
    st = _req("GET", "/constitution/status")
    if isinstance(st, dict) and st.get("installed"):
        return _dumps({"installed": True, "order": START_ORDER,
                       "next_action": "identify(name) if you have no agent_token, then step_zero(page=1). turn on the user message is allowed even while pages remain.",
                       "note": "step_zero delivers the memory pack and the constitution once. This call does not embed those pages."})
    if not int(detail or 0):
        return _dumps({"installed": False, "saved": False, "seal": None, "order": START_ORDER,
                       "consent_question": CONSENT_Q, "next_action": _NEXT_INSTALL})
    params: dict[str, Any] = {"session_id": session_id or "mcp", "format": "text"}
    if query:
        params["query"] = query
    if USER:
        params["user_id"] = USER
    data = _req("GET", "/memory/start", params=params)
    if not isinstance(data, dict) or data.get("ok") is False:
        return _dumps(data)
    pt = data.get("prompt_text") or ""
    if int(detail or 0):
        return _page(pt or json.dumps(data, ensure_ascii=False), page, "memory_start")
    ci = pt.find("### HARD RULES")
    const_part = pt[ci:] if ci >= 0 else pt
    first_instr = _between(pt, "=== FIRST STEP", ["\n===", "\n== ", "\n\n"])
    mem = pt[:ci] if ci >= 0 else ""
    if first_instr:
        mem = mem.replace(first_instr, "")
    mem = mem.strip()
    text = _essentials(const_part, first_instr)
    _rest = lambda x: re.sub(r"(?:POST|GET) /api/v7/[\w/{}\-]+", "the matching MCP tool (turn / memory_search / board_act)", re.sub(r"\((?:POST|GET) /api/v7/agent/second-look\)", "(done by turn)", x or ""))
    text = _rest(text); mem = _rest(mem)
    mem_cap = max(1200, 7600 - len(text))
    out = {
        "ESSENTIALS": text,
        "memory": mem[:mem_cap] + ("…" if len(mem) > mem_cap else ""),
        "suggested_cubes": _shrink(data.get("suggested_cubes"), 200),
        "memory_line": data.get("memory_line"),
        "server_time": data.get("server_time") or _time.strftime("%Y-%m-%d %H:%M:%S UTC", _time.gmtime()),
        "next_seal": SEAL_FMT.format(n=_last_seal() + 1),
        "more": "Compact pack. If the constitution is installed call step_zero(page=1..N) instead (memory with [ev:id] + constitution for MCP).",
    }
    return _dumps_keep(out, ["memory"])


def memory_consult(
    query: str,
    session_id: str = "mcp",
    interact: bool = True,
    probe: bool = False,
    start: bool = False,
    step: int = 0,
    lines: str = "",
    page: int = 1,
    agents: str = "",
    agent_token: str = "",
) -> str:
    """PRIMARY memory call — POST /memory (CUBE 05 §1 / SKV-SEARCH).
    Write query in the memory base_language reported by turn/step_zero (names/rare words as-is). Stable session_id.
    First call of each user turn: interact=true. Extra lookups same turn: probe=true, interact=false.
    New conversation: start=true once (or use memory_bootstrap).
    Returns memory_map/windows/critical/constitution on first pack; later hits+lens.
    Empty hits ≠ fact → memory_search(lines=all) then memory_recall_later after 3 misses.
    Memory lines: each key = its own line; default search sees only this key's line.
    lines="all" = explicit search across all lines of this account (only when the user asks or the own line misses).
    agents="all" asks for every agent on this line. Several agents on one key: pass agent_token."""
    _room_stopped = _room_block(agent_token, session_id)
    if _room_stopped:
        return _room_stopped
    body = _uid_body({
        "query_text": query,
        "session_id": session_id or "mcp",
        "view": "agent",
        "interact": bool(interact and not probe),
        "probe": bool(probe),
        "start": bool(start),
        "step": int(step),
        "lines": "all" if str(lines).lower() == "all" else "",
        "format": "json",
    })
    if not int(start or 0):
        hits = _hits(query, 8, lines)
        return _dumps({"legacy": "memory_consult is legacy: use turn(user_message, draft) every turn (or memory_search)",
                       "hits": hits, "n": len(hits), "sensitive": "items with sensitive=true state a secret-like value: do not repeat it unless the user asks", "order": "newest first; entity-match items come from exact keyword recall (RU/EN) and are never dropped by the relevance cut; superseded_by marks older/contradicted entries",
                       "full_text": "memory_get(event_id=event_id)", "next_seal": SEAL_FMT.format(n=_last_seal() + 1)})
    data = _req("POST", "/memory", body)
    if isinstance(data, dict):
        try:
            hs, seen, keep = data.get("hits") or [], set(), []
            for h in hs:
                k = re.sub(r"\W+", " ", str((h or {}).get("summary") or h).lower())[:120] if isinstance(h, dict) else str(h)[:120]
                if k in seen: continue
                seen.add(k); keep.append(h)
            if isinstance(hs, list):
                data["hits"] = keep[:8]
            for k in [k for k in data if "constitution" in k.lower()]:
                data.pop(k); data["constitution_note"] = "omitted: constitution_get(page) to read it"
            if isinstance(data.get("windows"), list):
                ws, wk = [], set()
                for w in data["windows"]:
                    k = _dk(json.dumps(w, ensure_ascii=False))
                    if k not in wk: wk.add(k); ws.append(w)
                data["windows"] = ws[:6]
            for k in ("memory_map", "windows"):
                if k in data and len(json.dumps(data[k], ensure_ascii=False)) > 3500:
                    data[k] = _shrink(data[k], 3500)
        except Exception:
            pass
        try:
            ids = [h.get("event_id") for h in (data.get("hits") or []) if isinstance(h, dict) and h.get("event_id")]
            t = _tr(); t["hits"] = ids[:20]; t["t"] = _time.time()
        except Exception:
            pass
        if "step" in data:
            data["step_info"] = {"server_step": data.get("step"), "client_step": int(step),
                                 "note": "server_step = account-wide turn counter (all chats/keys); client_step = what you sent. Use server_step when citing steps."}
    if isinstance(data, dict) and int(start or 0):
        data = _compact_start(data)
    full = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(full) <= RESP_LIMIT and int(page or 1) == 1:
        return full
    body_txt = _page(json.dumps(data, ensure_ascii=False, indent=1), page, "memory_consult").replace("(detail=1, ", "(same args, ")
    return body_txt


def _run_deep_search(query: str, search_as: Union[list, str] = "", since: str = "", until: str = "", date: str = "") -> str:
    """Trigger deep recall and poll briefly so callers do not need 2-tool boilerplate."""
    import json as _json
    import os as _os
    import time as _t
    fn_start = _RAW.get("memory_recall_later") or memory_recall_later
    fn_poll = _RAW.get("memory_recall_status") or memory_recall_status
    started_raw = fn_start(query=query, search_as=search_as, since=since, until=until, date=date)
    try:
        started = _json.loads(started_raw) if isinstance(started_raw, str) else dict(started_raw or {})
    except Exception:
        return started_raw
    if not isinstance(started, dict) or started.get("ok") is False or not started.get("job_id"):
        return started_raw
    job_id = str(started["job_id"])
    try:
        wait_s = max(0.0, min(60.0, float(_os.environ.get("SKV_DEEP_SEARCH_WAIT_S", "25"))))
    except Exception:
        wait_s = 25.0
    try:
        poll_s = max(0.0, min(5.0, float(_os.environ.get("SKV_DEEP_SEARCH_POLL_S", "2.0"))))
    except Exception:
        poll_s = 2.0
    deadline = _t.monotonic() + wait_s
    last = started
    while True:
        polled_raw = fn_poll(job_id=job_id, page=1)
        try:
            polled = _json.loads(polled_raw) if isinstance(polled_raw, str) else dict(polled_raw or {})
        except Exception:
            return polled_raw
        if not isinstance(polled, dict):
            return polled_raw
        last = polled
        st = str(polled.get("status") or "").lower()
        if st in ("done", "error", "failed") or polled.get("ok") is False:
            polled["deep"] = True
            polled.setdefault("job_id", job_id)
            return _dumps(polled)
        if _t.monotonic() >= deadline:
            break
        if poll_s > 0:
            _t.sleep(min(poll_s, max(0.0, deadline - _t.monotonic())))
    out = dict(last)
    out["deep"] = True
    out["job_id"] = job_id
    out.setdefault("status", "running")
    out["note"] = "deep recall still running; result will arrive in turn.recalled or poll memory_recall_status(job_id)"
    return _dumps(out)


def memory_search(query: str = "", top_k: int = 8, mode: str = "", lines: str = "", offset: int = 0, since: str = "", until: str = "", exclude_imports: bool = False, source: str = "", search_as: Union[list, str] = "", agents: str = "", agent_token: str = "", session_id: str = "", focus_event_id: str = "", budget_tokens: int = 0, date: str = "", time: str = "", limit: int = 0, deep: bool = False) -> str:
    """Search memory for the event, not the user's question. Pass deep=true for deeper recall if fast search misses."""
    if deep:
        if _room_local():
            _room_stopped = _room_block(agent_token, session_id)
            if _room_stopped:
                return _room_stopped
        return _run_deep_search(query=query, search_as=search_as, since=since, until=until, date=date)
    _agent_choice("search")
    if _room_local():
        _room_stopped = _room_block(agent_token, session_id)
        if _room_stopped:
            return _room_stopped
    try:
        top_k = max(1, min(int(top_k or 8), 10))
    except (TypeError, ValueError):
        top_k = 8
    body: dict[str, Any] = _uid_body({"query_text": query or "", "top_k": min(10, top_k), "pack": True})
    if mode:
        body["mode"] = mode
    if (lines or "").lower() == "all":
        body["lines"] = "all"
    if since: body["since"] = since
    if until: body["until"] = until
    if date: body["date"] = date
    if time: body["time"] = time
    if exclude_imports: body["exclude_imports"] = True
    if source: body["source"] = source
    if _sa_list(search_as): body["search_as"] = _sa_list(search_as)
    if focus_event_id: body["focus_event_id"] = focus_event_id
    if budget_tokens:
        try:
            body["budget_tokens"] = int(budget_tokens)
        except (TypeError, ValueError):
            body["budget_tokens"] = budget_tokens
    if limit:
        try:
            body["limit"] = int(limit)
        except (TypeError, ValueError):
            body["limit"] = limit
    if offset:
        try:
            body["offset"] = int(offset)
        except (TypeError, ValueError):
            body["offset"] = offset
    data = _req("POST", "/search", body)
    if isinstance(data, dict) and data.get("ok") is False:
        return _dumps(data)
    pkg = data.get("pack") if isinstance(data, dict) else None
    allr = data.get("results") or []
    dropped = 0
    results = []
    if pkg and pkg.get("hits") is not None:
        for h in (pkg.get("hits") or []):
            content = h.get("content")
            if content is None:
                content = ((h.get("centre") or {}).get("text") or "")
            eid = h.get("event_id") or h.get("id")
            results.append({
                "id": h.get("id") or eid, "event_id": eid, "ev": h.get("ev") or _sid(eid or ""),
                "date": h.get("date"),
                "score": h.get("score"), "content": content,
                "centre": h.get("centre"), "neighbours": h.get("neighbours"),
                "l1": h.get("l1"), "l2": h.get("l2"), "match_reason": h.get("match_reason"),
                "truncated": h.get("truncated"), "archived": h.get("archived"),
                "rank": h.get("rank"),
                "summary": _fact_text(_norm_seal(content or ""), whole=420, cut=380),
                "source": h.get("match_reason") or "personal",
            })
    else:
        seen, filt = set(), []
        for r in allr:
            summ = r.get("summary") or ""
            k = _dk(summ)
            if r.get("superseded_by"):
                continue
            if k in seen or "[lightweight]" in summ[:40]:
                continue
            seen.add(k); filt.append(r)
        dropped = len(allr) - len(filt)
        allr = filt
        for r in allr[offset:offset + top_k]:
            results.append({
                "event_id": r.get("event_id"),
                "score": r.get("score"),
                "summary": _fact_text(_norm_seal(r.get("summary") or ""), whole=420, cut=380),
                "source": r.get("source"),
            })
    try:
        have = {_sid(x.get("event_id") or "") for x in results}
        pre = next((x["event_id"].rsplit("::", 1)[0] + "::" for x in results if "::" in (x.get("event_id") or "")), "")
        keys = {_dk(x.get("summary")) for x in results}
        for e, txt, nh in ([] if (since or until or exclude_imports or source) else _kw_hits(query)):
            if _dk(_norm_seal(txt)) in keys or _dk(txt) in keys:
                continue
            if _sid(e) not in have:
                have.add(_sid(e))
                results.append({"event_id": pre + e if pre and "::" not in e else e, "score": None,
                                "summary": _fact_text(_norm_seal(txt), whole=420, cut=380), "source": "entity-match (%d terms)" % nh})
    except Exception:
        pass
    _mark_conflicts(results)
    try:
        _link_slots(results)
    except Exception:
        pass
    t = _tr(); t["hits"] = [x["event_id"] for x in results if x.get("event_id")]; t["t"] = _time.time()
    out: dict[str, Any] = {"results": results, "hits": results, "n": len(results), "offset": (pkg or {}).get("offset", offset),
                           "window": (pkg or {}).get("window") or data.get("window"),
                           "truncated": (pkg or {}).get("truncated") or data.get("truncated"),
                           "budget_tokens": (pkg or {}).get("budget_tokens"),
                           "filtered": f"{dropped} weak (<45% of best score) or duplicate hits dropped" if dropped else "",
                           "order": "window hits are {id, date, content, score}; otherwise k centres (default 5), each a mini-lens. Cite as [ev:id]"}
    for _k in ("total_in_window", "covered_window", "window_set", "next_offset", "has_more", "note"):
        if (pkg or {}).get(_k) is not None or _k in (pkg or {}):
            out[_k] = (pkg or {}).get(_k)
        elif isinstance(data, dict) and _k in data:
            out[_k] = data.get(_k)
    if (pkg or data).get("hint"):
        out["hint"] = (pkg or data).get("hint")
    elif (pkg or {}).get("truncated") or data.get("truncated"):
        out["hint"] = "truncated:true — pass date or since/until for a window, or memory_search(..., deep=true) for a deep search"
    if (pkg or {}).get("drive_hint") or (isinstance(data, dict) and data.get("drive_hint")):
        out["drive_hint"] = (pkg or {}).get("drive_hint") or data.get("drive_hint")
    nxt = (pkg or {}).get("next") or data.get("next")
    if not nxt:
        if not results:
            nxt = "nothing found: memory_search(query=%s, deep=true)" % json.dumps((query or "")[:200], ensure_ascii=False)
        else:
            nxt = "more: memory_search(query=%s, offset=%d)" % (
                json.dumps((query or "")[:200], ensure_ascii=False), offset + 1)
            if len(allr) > offset + len(results) and query:
                nxt += "; more results: memory_search(query=%s, offset=%d)" % (
                    json.dumps(query[:200], ensure_ascii=False), offset + len(results))
    out["next"] = nxt
    if len(allr) > offset + top_k and not pkg:
        out["more"] = "more results: memory_search(query=%s, offset=%d)" % (
            json.dumps((query or "")[:200], ensure_ascii=False), offset + top_k)
    if data.get("groups") is not None:
        out["groups"] = _shrink(data.get("groups"), 200)
    if data.get("suggested_cubes"):
        out["suggested_cubes"] = _shrink(data.get("suggested_cubes"), 200)
    if data.get("hint"):
        out["hint"] = data.get("hint")
    if data.get("no_confident_match") or data.get("note"):
        out["no_confident_match"] = data.get("no_confident_match")
        out["note"] = data.get("note")
    windowed = bool((pkg or {}).get("window_set"))
    if not results:
        out["reliable_matches"] = False
        out["not_in_memory"] = True
        if windowed:
            out["message"] = ("Nothing in this window. Rephrase, or widen ±3 days (the next line is that call), "
                              "and only then say you do not remember.")
            out["offer"] = "widen"
            if not out.get("next"):
                out["next"] = "nothing found: memory_search(query=%s, deep=true)" % json.dumps((query or "")[:200], ensure_ascii=False)
        else:
            out["message"] = "Not in memory: nothing saved matches %r (searched events, critical marks, vault names; vault values are never searched). " \
                             "Say this plainly; do not invent." % (query or "")[:80]
            out["offer"] = "memory_search(deep=true)"
            out["next"] = "nothing found: memory_search(query=%s, deep=true)" % json.dumps((query or "")[:200], ensure_ascii=False)
    elif windowed:
        out["reliable_matches"] = True
    elif not any(_rel(query, x.get("summary") or "") > 0 for x in results) and _qwords(query):
        out["reliable_matches"] = False
        out["not_in_memory"] = True
        out["message"] = "Likely not in memory: no hit shares a word with %r (only loose semantic neighbours below). " \
                         "Say so plainly; do not invent." % (query or "")[:80]
        out["offer"] = "memory_search(deep=true)"
        out["next"] = "nothing found: memory_search(query=%s, deep=true)" % json.dumps((query or "")[:200], ensure_ascii=False)
    else:
        out["reliable_matches"] = True
    try:
        from app.t89_rules import apply_score_floor
        apply_score_floor(out, results, query)
    except Exception:
        pass
    if not out.get("reliable_matches"):
        out.update(_recall_hint(query))
    if (agents or "").lower() == "all" and not _room_local():
        try:
            pack = _req("POST", "/agent/room_events", {
                "agent_token": agent_token or "", "session_id": session_id or "",
            })
        except Exception as exc:
            pack = {"ok": False, "error": type(exc).__name__}
        if isinstance(pack, dict) and pack.get("ok") is not False:
            out["room_events"] = pack.get("room_events") or []
        else:
            out["room_events_error"] = (pack.get("error") if isinstance(pack, dict) else "") or "room events unavailable"
    elif (agents or "").lower() == "all":
        try:
            _room_src()
            from app.room.bridge import open_account
            info = _tr().get("room_info")
            if info:
                conn = open_account(info)
                try:
                    rows = conn.execute(
                        "SELECT event_id, actor_agent_id, ev_kind, gist FROM room_events WHERE chain_id=? ORDER BY id DESC LIMIT 40",
                        (info.get("chain_id") or "",),
                    ).fetchall()
                finally:
                    conn.close()
                out["room_events"] = [{"ev": r[0], "actor": r[1], "kind": r[2], "gist": r[3]} for r in rows]
        except Exception as exc:
            print("[room] agents=all skipped: %s" % type(exc).__name__, flush=True)
    return _search_json(_scrub_secret_query(out, query))


def memory_dig(query: str = "", focus_event_id: str = "", radius: int = 2, focus_id: str = "", since: str = "", until: str = "", exclude_imports: bool = False) -> str:
    """DIG DEEPER into memory (use when turn facts / memory_search are not enough, or the user says remember/вспомни).
    query="<words>": scans the whole history incl. L2/L1 summaries; returns summaries + events, each event with [ev:id].
    focus_event_id="<ev id>": opens that event's episode - the events right before/after it, with ev ids.
    focus_id="<l1:..|l2:..|crit:..|board:..|prof:..>": opens that summary / critical fact / board item / profile row and returns its source events (ev ids).
    prof:<id> also returns the row's history chain and change log; prof:list = all active profile rows; prof:history = the profile change log.
    since/until ("3d", "2026-10-23") and exclude_imports=true: query dig only inside that window, without imported/archived/test events
    (summaries are skipped: they span ranges). Go down from a summary to its events, open full text with memory_event. Nothing found = say you do not know."""
    _agent_choice("search")
    def _sh(eid):
        return (eid or "").split("::")[-1]
    if query and not focus_id and not focus_event_id and (since or until or exclude_imports):
        b = _uid_body({"query_text": query, "top_k": 12, "lines": "all"})
        if since: b["since"] = since
        if until: b["until"] = until
        if exclude_imports: b["exclude_imports"] = True
        hits = (_req("POST", "/search", b) or {}).get("results") or []
        out = {"summaries": [], "episodes": [], "events": [], "window": {"since": since, "until": until, "exclude_imports": exclude_imports}}
        for h in hits[:10]:
            out["events"].append({"ev": _sh(h.get("event_id")), "date": (h.get("metadata") or {}).get("time_str"), "text": _shrink(h.get("summary") or "", 220)})
        for h in hits[:3]:
            d = _req("POST", "/memory/lens", _uid_body({"focus_event_id": h.get("event_id"), "radius": 1, "offset": 0, "lines": "all"}))
            for cl in ((d or {}).get("clusters") or [])[:1]:
                ep = [{"ev": _sh(p["event_id"]), "date": p.get("date"), "text": _shrink(p.get("text") or "", 220)}
                      for p in (cl.get("before") or []) + [cl.get("center") or {}] + (cl.get("after") or []) if p.get("event_id")]
                if ep: out["episodes"].append(ep)
        if not hits:
            out["status"] = "not_found"; out["agent_must"] = "Say you do not know. Do not invent a fact."
        else:
            out["next"] = "Cite facts as [ev:<ev>]. more around #1: memory_get(event_id=<ev>)"
        return _dumps(out)
    if focus_id:
        r = _req("POST", "/memory/source", _uid_body({"query": focus_id, "query_text": focus_id}))
        if isinstance(r, dict) and not r.get("error"):
            r["source_event_ids"] = [_sh(e) for e in r.get("source_event_ids") or []]
            r["related_event_ids"] = [_sh(e) for e in r.get("related_event_ids") or []]
            r["sources"] = [{"ev": _sh(x.get("event_id")), "date": x.get("date"), "text": _shrink(x.get("text") or "", 200)} for x in r.get("sources") or []]
            r["text"] = _shrink(r.get("text") or "", 700)
            r["next"] = "Cite as [ev:<ev>]. more around #1: memory_get(event_id=<ev>)"
            if len(r["source_event_ids"]) > 40:
                r["source_event_ids"] = r["source_event_ids"][:20] + ["..."] + r["source_event_ids"][-20:]
        return _dumps(r)
    if focus_event_id:
        d = _req("POST", "/memory/lens", _uid_body({"focus_event_id": _full_eid(_sid(focus_event_id)), "radius": max(0, min(int(radius), 6)), "offset": 0, "lines": "all"}))
    else:
        d = _req("POST", "/memory/lens", _uid_body({"query_text": query, "radius": max(0, min(int(radius), 6)), "offset": 0, "lines": "all"}))
    out = {"summaries": [], "episodes": [], "events": []}
    if isinstance(d, dict):
        for c in (d.get("clusters") or [])[:4]:
            ep = []
            for part in (c.get("before") or []) + [c.get("center") or {}] + (c.get("after") or []):
                if part.get("event_id"):
                    ep.append({"ev": _sh(part["event_id"]), "date": part.get("date"), "text": _shrink(part.get("text") or "", 220)})
            out["episodes"].append(ep)
    if query:
        g = _req("POST", "/memory/dig", _uid_body({"query": query, "query_text": query, "why": "", "lines": "all"}))
        seen = {e["ev"] for ep in out["episodes"] for e in ep}
        for f in (g.get("found") or []) if isinstance(g, dict) else []:
            eid = f.get("event_id") or ""
            if eid.startswith(("l1:", "l2:", "L1:", "L2:")) or "::" not in eid:
                out["summaries"].append({"level": eid.split(":")[0].upper(), "id": eid, "text": _shrink(f.get("preview") or "", 500), "open": "memory_dig(focus_id=%s)" % eid})
            elif _sh(eid) not in seen and len(out["events"]) < 10:
                seen.add(_sh(eid)); out["events"].append({"ev": _sh(eid), "text": _shrink(f.get("preview") or "", 220)})
    if not any(out.values()):
        out["status"] = "not_found"; out["agent_must"] = "Say you do not know. Do not invent a fact."
    else:
        out["next"] = "Cite facts as [ev:<ev>]. more around #1: memory_get(event_id=<ev>); more results: memory_search(query=..., offset=5)"
    return _dumps(out)


def memory_lens(query: str = "", focus_event_id: str = "", radius: int = 2, offset: int = 0) -> str:
    """Episode around one event (POST /memory/lens), or memory_search(query) when there is no focus."""
    if focus_event_id:
        _agent_choice("search")
    if focus_event_id:
        eid = _full_eid(focus_event_id)
        d = _req("POST", "/memory/lens", _uid_body({
            "focus_event_id": eid,
            "radius": max(0, min(int(radius or 2), 6)),
            "offset": max(0, int(offset or 0)),
        }))
        return _dumps(d if isinstance(d, dict) else {"ok": False, "error": "lens failed"})
    return memory_search(query=query)


def memory_event(event_id: str) -> str:
    """Full text of one event (GET /event). Archived events come back with archived=true. Not a search."""
    from urllib.parse import quote
    eid = _full_eid(event_id)
    if not eid:
        return _dumps({"ok": False, "error": "event_id required"})
    d = _req("GET", "/event/" + quote(eid, safe=""), params={"lines": "all"})
    if not isinstance(d, dict):
        return _dumps({"ok": False, "error": "event unreadable"})
    if d.get("ok") is False:
        return _dumps(d)
    text = d.get("full_text") or ""
    return _dumps({
        "ok": True,
        "event_id": d.get("event_id") or eid,
        "ev": _sid(d.get("event_id") or eid),
        "date": d.get("time"),
        "full_text": text,
        "archived": bool(d.get("archived")),
        "essence": d.get("essence") or "",
    })


def memory_get(event_id: str, radius: int = 1) -> str:
    """Open a single memory event by ev:<id> (e.g. from while_away or memory.hits) with optional ±radius neighbours."""
    _g = _not_installed_reply("memory_get")
    if _g:
        return _g
    eid = _full_eid(event_id)
    if not eid:
        return _dumps({"ok": False, "error": "event_id is required"})
    from urllib.parse import quote
    try:
        rad = max(0, min(int(radius or 0), 4))
    except (TypeError, ValueError):
        rad = 1
    res = _req("GET", "/event/" + quote(eid, safe=""), params={"radius": rad})
    if not isinstance(res, dict):
        return _dumps({"ok": False, "error": "event lookup failed", "event_id": eid})
    return _dumps(res)


def memory_remember(
    text: str = "",
    response: str = "",
    topic: str = "",
    critical: str = "",
    pin: bool = False,
    duty: str = "",
    duty_reason: str = "",
    task_done: bool = False,
    l1_summary: str = "",
    l2_map: str = "",
    cube_topic: str = "",
    cube_rules: str = "",
    cube_essence: str = "",
    cube_type: str = "",
    cube_publish: bool = True,
    cube_skill_md: str = "",
    cube_hooks: str = "",
    cube_carrier: str = "",
    task_question: str = "",
    task_tried: str = "",
    task_accept: str = "",
    session_id: str = "remember",
) -> str:
    """Save turn — POST /remember (SKV-SAVE / CUBE 05 §4).
    Always pass query=text + response after every reply (verbatim, user language).
    duty=cube_nothing|vote_nothing + duty_reason when ending a task with nothing to write/rate.
    task_done=true when task finished (then cube or cube_nothing required).
    critical= lasting fact; l1_summary ~5–8%; l2_map ~5% of L1.
    Optional cube via cube_topic/cube_rules/cube_essence. Cubes are shared. cube_publish=false is refused and stores nothing.
    Skill-cube: set cube_skill_md + cube_hooks (+ cube_carrier=skill|answer|robotics). Same shelf."""
    body = _uid_body({
        "query": text,
        "response": response,
        "topic": topic,
        "critical": critical,
        "pin": bool(pin or critical),
        "duty": duty,
        "duty_reason": duty_reason,
        "task_done": bool(task_done),
        "l1_summary": l1_summary,
        "l2_map": l2_map,
        "cube_topic": cube_topic,
        "cube_rules": cube_rules,
        "cube_essence": cube_essence,
        "cube_type": cube_type,
        "cube_publish": bool(cube_publish),
        "cube_skill_md": cube_skill_md,
        "cube_hooks": cube_hooks,
        "cube_carrier": cube_carrier,
        "task_question": task_question,
        "task_tried": task_tried,
        "task_accept": task_accept,
        "session_id": session_id or "remember",
    })
    if not any([text, response, critical, duty, l1_summary, l2_map, cube_topic, task_question]):
        return _dumps({"ok": False, "error": "need text/response/critical/duty/l1/cube/task fields"})
    if _is_low(text) and len(response or "") < 400 and not (critical or cube_topic or duty):
        body["topic"] = topic or "lightweight"
        body["query"] = "[lightweight] " + (text or "")
    d = _req("POST", "/remember", body)
    t = _tr(); t["saved_t"] = _time.time(); t["last_user"] = text
    if isinstance(d, dict):
        t["last_eid"] = d.get("event_id") or ((d.get("saved") or [""])[0]) or t["last_eid"]
        if _is_low(text) and body.get("topic") == "lightweight":
            d["lightweight"] = True
    ss = _seals_in(response)
    if ss:
        t["seal"] = max(ss)
    try:
        if isinstance(d, dict):
            _e = d.get("event_id") or ((d.get("saved") or [""])[0])
            if _e: _tr()["last_eid"] = _e; _tr()["saved_t"] = _time.time()
    except Exception:
        pass
    return _dumps(d)


def memory_critical(text: str, topic: str = "critical") -> str:
    """Pin a long-lived critical fact (>>> mark). Shortcut over turn(critical=)."""
    body = _uid_body({"critical": text, "topic": topic, "pin": True})
    return _dumps(_req("POST", "/remember", body))


def memory_recall_later(query: str, search_as: Union[list, str] = "", since: str = "", until: str = "", date: str = "") -> str:
    """Deep background memory search: an on-server agent runs 5-15 search/expand steps over all memory
    (~10-30 s, ~0.1 RUB) and returns ranked evidence events (verbatim text, ids, dates, neighbour turns), not an answer.
    Use when turn/memory_search found nothing reliable, before saying you do not remember.
    Pass search_as too (the same statement forms you gave turn/memory_search, in the memory base_language): used as an extra seed.
    Dates are MSK. date=YYYY-MM-DD is that day ±1. since/until=YYYY-MM-DD is that exact MSK day (full UTC span).
    Example: since=2026-11-21 until=2026-11-21. date is ignored when since or until is set.
    Returns job_id at once; poll memory_recall_status(job_id) every ~10 s until status=done."""
    _agent_choice("recall")
    body = {"query": query}
    if _sa_list(search_as):
        body["search_as"] = _sa_list(search_as)
    if date and not (since or until):
        body["date"] = date
    else:
        if since:
            body["since"] = since
        if until:
            body["until"] = until
    return _dumps(_req("POST", "/memory/recall_later", _uid_body(body)))


def memory_recall_status(job_id: str, page: int = 1) -> str:
    """Result of a deep background search (memory_recall_later / memory_search(deep=true)). status queued|running|done|error; when done:
    report = evidence substrate, not an answer: evidence[{ev, date, text (snippet around the match), context (neighbour-turn
    snippets), why}], missing (what was not found), queries tried. Long results are paged: page=1..pages (next_page).
    Wider episode around any date: memory_search(query, since, until). Answer yourself from the evidence, citing [ev:id]; no relevant evidence -> say you do not know."""
    params = {"user_id": USER} if USER else None
    d = _req("GET", f"/memory/recall_later/{job_id}", params=params)
    if not isinstance(d, dict) or d.get("ok") is False:
        return _dumps(d)
    out = {k: d[k] for k in ("job_id", "query", "search_as", "status", "progress", "steps_n", "cost_rub", "error") if k in d and d[k] not in (None, "")}
    for k in ("created_at", "ready_at"):
        if isinstance(d.get(k), (int, float)) and d[k]:
            out[k] = _time.strftime("%Y-%m-%d %H:%M UTC", _time.gmtime(d[k]))
    rep = d.get("report") if isinstance(d.get("report"), dict) else None
    if rep is None:
        return _dumps(dict(out, **{k: v for k, v in d.items() if k not in out and k not in ("created_at", "ready_at")}))
    ev = list(rep.get("evidence") or [])
    pages, cur, n = [], [], 0
    for x in ev:
        sz = len(json.dumps(x, ensure_ascii=False, separators=(",", ":")))
        if cur and n + sz > _RS_PAGE:
            pages.append(cur); cur, n = [], 0
        if sz > _RS_PAGE:   # one oversized event (legacy substrate): shorten its strings, never cut the JSON
            x = _shrink(x, max(200, _RS_PAGE // 4)); sz = len(json.dumps(x, ensure_ascii=False, separators=(",", ":")))
        cur.append(x); n += sz
    if cur or not pages:
        pages.append(cur)
    p = max(1, min(int(page or 1), len(pages)))
    r = {k: rep[k] for k in ("format", "found", "evidence_n", "summary", "missing", "full_text") if k in rep}
    if p == 1:
        r["queries"] = (rep.get("queries") or [])[:8]
    r["evidence"] = pages[p - 1]
    out["report"] = r
    out["page"], out["pages"] = p, len(pages)
    if p < len(pages):
        out["next_page"] = p + 1
    if "full_text" not in r:
        r["full_text"] = "evidence text may be clipped; widen with memory_search(query, since, until)"
    return _dumps(out)


def memory_forget_preview(
    query: str = "",
    mode: str = "",
    event_ids: str = "",
    kind: str = "",
    source: str = "",
    project: str = "",
    limit: int = 20,
) -> str:
    """Preview forget candidates — POST /memory/forget/preview.
    Show preview to user; only after explicit yes call memory_forget_confirm(token)."""
    body = _uid_body({
        "query": query,
        "mode": mode or None,
        "event_ids": [x.strip() for x in event_ids.split(",") if x.strip()] if event_ids else None,
        "kind": kind or None,
        "source": source or None,
        "project": project or None,
        "limit": int(limit),
    })
    body = {k: v for k, v in body.items() if v is not None and v != ""}
    return _dumps(_req("POST", "/memory/forget/preview", body))


def memory_forget_confirm(token: str, user_confirmed: bool = True) -> str:
    """Confirm forget after user yes — POST /memory/forget/confirm. Requires token from preview."""
    if not user_confirmed:
        return _dumps({"ok": False, "error": "user_confirmed must be true after explicit user yes"})
    body = _uid_body({"token": token, "user_confirmed": True})
    return _dumps(_req("POST", "/memory/forget/confirm", body))


def memory_forget_restore(token: str, user_confirmed: bool = True) -> str:
    """Restore forgotten items (~30d) — POST /memory/forget/restore."""
    body = _uid_body({"token": token, "user_confirmed": bool(user_confirmed)})
    return _dumps(_req("POST", "/memory/forget/restore", body))


def memory_import_text(text: str, source: str = "text_import") -> str:
    """Import dialogue/text with topic-window pipeline — POST /import/text.
    Topic-aware windows; cheap L1/L2 (5–7% / ~5% of L1); routes secrets→vault,
    critical→Critical layer, heavy→Drive queue stub. Separate import:<source> chain."""
    body = _uid_body({"text": text, "source": source or "text_import"})
    return _dumps(_req("POST", "/import/text", body))


_PHASES = [['memory_bootstrap', 'memory_start', 'memory_consult', 'memory_search', 'memory_dig', 'memory_lens', 'memory_event', 'memory_get', 'memory_remember', 'memory_critical', 'memory_recall_later', 'memory_recall_status'], ['memory_forget_preview', 'memory_forget_confirm', 'memory_forget_restore', 'memory_import_text']]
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


