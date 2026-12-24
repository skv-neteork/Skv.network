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


def board_list(history: int = 0, status: str = "", project: str = "") -> str:
    """Your task board: items with status todo|doing|blocked|done|parked, priority (1 high..3 low), parent_id (subtask of),
    waiting_for (who blocks it; "user" = waiting for the user), result + result_event for done items.
    status="todo,doing" filters; project="<slug>" filters by folder; history=N adds the last N changes. Change items with board_act."""
    params: dict[str, Any] = {}
    if USER:
        params["user_id"] = USER
    if history:
        params["history"] = int(history)
    if status:
        params["status"] = status
    if project:
        params["project"] = project
    d = _req("GET", "/board", params=params or None)
    try:
        idx = {x["id"]: x for x in (_req("POST", "/memory/source", _uid_body({"query": "index", "query_text": "index"})) or {}).get("index") or []}
        bl = {k: v for k, v in idx.items() if k.startswith("board:")}
        if isinstance(d, dict):
            if (project or status) and isinstance(d.get("items"), list):
                _allowed = {"board:" + str(it.get("item_id") or "") for it in d["items"] if it.get("item_id")}
                bl = {k: v for k, v in bl.items() if k in _allowed}
            d["source_links"] = {k: {"src": v.get("src"), "status": v.get("status")} for k, v in bl.items()}
            d["links_note"] = "Each item id board:<item_id>: memory_search(query=board:<item_id>) returns its creation/closing events."
    except Exception:
        pass
    return _dumps(d)


def board_act(
    action: str,
    item_id: str = "",
    text: str = "",
    title: str = "",
    kind: str = "",
    priority: int = 0,
    parent_id: str = "",
    waiting_for: str = "",
    result: str = "",
    event_id: str = "",
    key: str = "",
    agent_token: str = "",
    session_id: str = "",
    expected_rev: int = -1,
    project: str = "",
    ttl: str = "",
    expires_at: str = "",
    ops: Optional[Union[list, str]] = None,
) -> str:
    """Change the task board. Actions:
    add (title, text, kind=task|note|resource, priority 1..3, parent_id, waiting_for; item_id optional, auto T01..) ->
      new item, status todo (blocked if waiting_for). Linked to the latest turn event.
    add_subtask (parent_id required + same fields as add).
    update (item_id + any of title, text, priority, parent_id, waiting_for ("-" clears)).
    start (item_id) -> doing.   block (item_id, waiting_for="user"|<who/what>) -> blocked.
    done (item_id, result="<what was achieved>") -> done; result is REQUIRED; stores the closing turn event (event_id or latest).
    park (item_id) -> parked (kept, out of the way).   reopen (item_id) -> todo.   remove (item_id).
    Old names still work: edit=update, progress=start, undo=reopen, important/unimportant (priority 1/2).
    Use it when the user asks to track/change/close something, when you start or finish board work, and when turn
    shows board_hint "looks done?". Secrets only as [vault:name].
    key="<idempotency key, e.g. the source ev id>": add with a key that already exists returns the old item (idempotent:true), adds nothing.
    claim(item_id, expected_rev) before doing when several agents share the key; pass agent_token. 409 if another agent holds it. release frees it.
    Any identified agent on this memory line may done or cancel; pinned rows stay. kind=result when finished, kind=handoff if you stop midway.
    project=<slug> puts a new card in that folder (auto-creating the chain-scoped folder if needed). action=create_folder (or kind=folder) creates a folder explicitly; action=pin/unpin focuses a project folder."""
    _stopped = _room_block(agent_token, session_id)
    if _stopped:
        return _stopped
    body = _uid_body({"id": item_id, "action": action, "text": text, "title": title, "kind": kind,
                      "priority": int(priority) if priority else None, "parent_id": parent_id, "waiting_for": waiting_for,
                      "result": result, "event_id": _full_eid(event_id) if event_id else "", "key": key,
                      "agent_token": agent_token or "", "session_id": session_id or "",
                      "expected_rev": None if expected_rev in (-1, None) else int(expected_rev),
                      "project": project or "", "ttl": ttl or "", "expires_at": expires_at or ""})
    if ops is not None and ops != "":
        body["ops"] = ops
    return _dumps(_req("POST", "/board", body))


def map_query(project: str = "", q: str = "", depth: int = 1, include_archived: bool = False) -> str:
    """Project map: skeleton of active nodes, or match id/title/aliases and 1..2 hop neighbors. POST /map/query."""
    params = {"project": project or "", "q": q or "", "depth": int(depth or 1), "include_archived": bool(include_archived)}
    if USER:
        params["user_id"] = USER
    return _dumps(_req("GET", "/map/query", params=params))


def board(
    action: str = "list",
    item_id: str = "",
    title: str = "",
    text: str = "",
    kind: str = "",
    priority: int = 0,
    parent_id: str = "",
    waiting_for: str = "",
    result: str = "",
    status: str = "",
    history: int = 0,
    project: str = "",
    key: str = "",
    expected_rev: int = -1,
    ttl: str = "",
    expires_at: str = "",
    event_id: str = "",
    agent_token: str = "",
    session_id: str = "",
    ops: Optional[Union[list, str]] = None,
) -> str:
    """Unified task board router: action=list (optional status/history) or add|add_subtask|update|start|block|done|park|reopen|claim|release|remove|pin|unpin|create_folder|move|cleanup (batch ops)."""
    act = (action or "list").strip().lower()
    fn = lambda name: _RAW.get(name) or globals()[name]
    if act == "list":
        return fn("board_list")(history=history, status=status, project=project)
    return fn("board_act")(
        action=act, item_id=item_id, text=text, title=title, kind=kind,
        priority=priority, parent_id=parent_id, waiting_for=waiting_for,
        result=result, event_id=event_id, key=key, agent_token=agent_token,
        session_id=session_id, expected_rev=expected_rev, project=project,
        ttl=ttl, expires_at=expires_at, ops=ops,
    )


_PHASES = [['board', 'board_list', 'board_act', 'map_query']]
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


