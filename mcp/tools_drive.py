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


def drive_connect(code: str = "") -> str:
    """Start Google Drive connect for this user.
    With no code, returns auth_url (state, access_type=offline, prompt=consent). Open that URL.
    Google redirects to /drive/callback and the refresh token is stored as [vault:drive_oauth].
    Pass a code only when you already have one. This tool never returns the token or the client secret."""
    if code:
        return _dumps(_req("POST", "/drive/connect", _uid_body({"code": code})))
    return _dumps(_req("GET", "/drive/connect"))


def drive_sync() -> str:
    """Scan this memory line's SKV folder. New files get a description, changed files update, removed files are marked dead."""
    return _dumps(_req("POST", "/drive/sync", _uid_body({})))


def drive_read(file_id: str, start: int = 0, limit: int = 262144) -> str:
    """Read a file from this line's Drive folder. Text and PDF come back as text. Large files return one part and next."""
    return _dumps(_req("POST", "/drive/read", _uid_body({
        "file_id": file_id, "start": int(start or 0), "limit": int(limit or 262144),
    })))


def drive_put(name: str, description: str, text: str = "", path: str = "", mime: str = "text/plain",
              content_b64: str = "", force_drive: bool = False, summary: str = "", tags: str = "") -> str:
    """Store a file on Drive (auto-routed for >1 MB, >16 KB text/code when Drive connected, force_drive=true, or image/audio/video/pdf) and index locally.
    For images/audio/video, pass compact description, summary, and tags so SKV indexes them with zero server LLM."""
    import base64
    body = {
        "name": name or "file",
        "description": description or "",
        "mime": mime or "text/plain",
        "path": path or "",
        "force_drive": bool(force_drive),
        "summary": summary or "",
        "tags": tags or "",
    }
    if content_b64:
        body["content_b64"] = content_b64
    elif text:
        body["content_b64"] = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return _dumps(_req("POST", "/drive/put", _uid_body(body)))


def drive_list() -> str:
    """Мой Drive: name, size, description, status and scan time for this memory line only."""
    return _dumps(_req("GET", "/drive/list"))


def drive_queue_list(status: str = "pending", limit: int = 50) -> str:
    """List import→Drive queue — GET /import/drive/queue.
    Agent drain: drive_queue_payload → upload to Drive folder "SKV Import" → drive_queue_complete.
    Replaces [drive:pending:…] stubs with [drive:url] on complete."""
    params = {"status": status or "pending", "limit": int(limit)}
    if USER:
        params["user_id"] = USER
    elif ENV_KEY:
        params["key"] = ENV_KEY
    return _dumps(_req("GET", "/import/drive/queue", params=params))


def drive_queue_payload(queue_id: int, max_bytes: int = 4000000) -> str:
    """Staged/URL payload as base64 — GET /import/drive/payload. Then MCP Drive create_file into SKV Import."""
    params = {"id": int(queue_id), "max_bytes": int(max_bytes)}
    if USER:
        params["user_id"] = USER
    elif ENV_KEY:
        params["key"] = ENV_KEY
    return _dumps(_req("GET", "/import/drive/payload", params=params))


def drive_queue_complete(queue_id: int, drive_url: str, drive_file_id: str = "") -> str:
    """Mark queue row done; replace [drive:pending:…] with [drive:url] — POST /import/drive/complete."""
    body = _uid_body({
        "id": int(queue_id),
        "drive_url": drive_url,
        "drive_file_id": drive_file_id or "",
    })
    if ENV_KEY and "key" not in body:
        body["key"] = ENV_KEY
    return _dumps(_req("POST", "/import/drive/complete", body))


def drive_queue_process(limit: int = 5, folder: str = "SKV Import") -> str:
    """Drain queue server-side if OAuth at /root/skv_drive; else needs_agent + use payload/complete.
    POST /import/drive/process."""
    body = _uid_body({"limit": int(limit), "folder": folder or "SKV Import"})
    if ENV_KEY and "key" not in body:
        body["key"] = ENV_KEY
    return _dumps(_req("POST", "/import/drive/process", body))


def drive(
    action: str = "list",
    file_id: str = "",
    name: str = "",
    description: str = "",
    text: str = "",
    path: str = "",
    mime: str = "text/plain",
    start: int = 0,
    limit: int = 262144,
    code: str = "",
    mode: str = "",
    cadence: str = "",
    retention_count: int = 12,
    user_confirmed: bool = False,
    query: str = "",
    content_b64: str = "",
    force_drive: bool = False,
    summary: str = "",
    tags: str = "",
) -> str:
    """Unified Google Drive router: action=connect|list|put|read|sync|search|status|backup|export."""
    act = (action or "list").strip().lower()
    fn = lambda name: _RAW.get(name) or globals()[name]
    if act == "connect":
        return fn("drive_connect")(code=code)
    if act == "list":
        return fn("drive_list")()
    if act == "put":
        return fn("drive_put")(
            name=name, description=description, text=text, path=path, mime=mime,
            content_b64=content_b64, force_drive=force_drive, summary=summary, tags=tags,
        )
    if act == "read":
        return fn("drive_read")(file_id=file_id, start=start, limit=limit)
    if act == "sync":
        return fn("drive_sync")()
    if act == "search":
        return _dumps(_req("GET", "/drive/search", params={"q": query or ""}))
    if act == "status":
        return _dumps(_req("GET", "/drive/status"))
    if act == "export":
        return _dumps(_req("POST", "/memory/export", _uid_body({})))
    if act == "backup":
        if (mode or "").strip().lower() == "schedule":
            if not user_confirmed:
                return _dumps({"ok": False, "error": "Changing backup schedule requires user_confirmed=true after user confirmation."})
            return _dumps(_req("POST", "/memory/backup/schedule", _uid_body({
                "cadence": cadence or "off",
                "retention_count": int(retention_count or 12),
            })))
        return _dumps(_req("POST", "/memory/backup/drive", _uid_body({
            "retention_count": int(retention_count or 12),
        })))
    return _dumps({"ok": False, "error": "unknown drive action: %r; use connect|list|put|read|sync|search|status|backup|export" % act})


_PHASES = [['drive', 'drive_connect', 'drive_sync', 'drive_read', 'drive_put', 'drive_list', 'drive_queue_list', 'drive_queue_payload', 'drive_queue_complete', 'drive_queue_process']]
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


