# Event detail, shelves, and calendar moved unchanged from v7_memory.
from app.routers import v7_core as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})

async def get_event_detail(event_id: str, radius: int = 0):
    import json
    """Возвращает полный текст события по ID (и опционально ±radius соседей по rowid)."""
    import sqlite3
    user_part = event_id.split("::")[0] if "::" in event_id else "test_user"
    tail = event_id.split("::")[-1].strip()
    db_name = user_part.replace("@", "").replace(".", "")

    import os as _os, re as _re
    row = None
    neighbours = []
    rad = max(0, min(int(radius or 0), 4))
    _p = ""
    candidates = [db_name, db_name.replace("+", ""), _re.sub(r"[^A-Za-z0-9_\-]", "", db_name)]
    if "::" not in event_id and _os.path.isdir("/data/skv/metadata_store"):
        for fn in sorted(_os.listdir("/data/skv/metadata_store")):
            if fn.endswith(".db"):
                candidates.append(fn[:-3])
    for _dn in dict.fromkeys(candidates):
        _cp = f"/data/skv/metadata_store/{_dn}.db"
        if not _os.path.exists(_cp):
            continue
        conn = sqlite3.connect(_cp, timeout=30)
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT rowid, event_id, time_str, essence, raw_dialogue, links_json, messages_count "
                    "FROM event_metadata WHERE event_id = ? OR event_id LIKE ? ORDER BY (event_id = ?) DESC, rowid DESC LIMIT 1",
                    (event_id, "%::" + tail, event_id),
                )
                row = cur.fetchone()
            except sqlite3.OperationalError:
                row = None
            if row:
                _p = _cp
            if row and rad > 0:
                # neighbour errors must never turn an existing event into 404
                try:
                    rid = row[0]
                    before = cur.execute(
                        "SELECT event_id, time_str, essence, raw_dialogue FROM event_metadata "
                        "WHERE rowid < ? ORDER BY rowid DESC LIMIT ?",
                        (rid, rad),
                    ).fetchall()
                    after = cur.execute(
                        "SELECT event_id, time_str, essence, raw_dialogue FROM event_metadata "
                        "WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
                        (rid, rad),
                    ).fetchall()
                    for ne, nt, ness, nraw in list(reversed(before)) + list(after):
                        neighbours.append({
                            "ev": ne.split("::")[-1],
                            "event_id": ne,
                            "time": nt,
                            "text": str(nraw or ness or "")[:400],
                        })
                except Exception:
                    neighbours = []
        finally:
            conn.close()
        if row:
            break

    if not row:
        raise HTTPException(404, "Event not found")

    from app import memory_v2 as _mv2
    _full, _arch = row[4], False
    try:
        from app import archive_recall as _ar
        if _ar.is_marker(_full):
            _c2 = sqlite3.connect(_p, timeout=30)
            try:
                _t = _ar.full_text(_c2, row[1])
            finally:
                _c2.close()
            if _t:
                _full, _arch = _t, True
    except Exception:
        pass
    out = {
        "event_id": row[1],
        "ev": row[1].split("::")[-1],
        "time": row[2],
        "essence": row[3],
        "full_text": _full,
        "archived": _arch,
        "links": json.loads(row[5]) if row[5] and row[5].strip() else [],
        "messages_count": row[6],
    }
    if rad > 0:
        out["neighbours"] = neighbours
    return _mv2.mask_obj(out)

async def shelf_ingest(req: ShelfIngestRequest):
    """Put a document, code file or email on its shelf. Chunked per kind: code by function/class (path+version), docs by section, email with sender+date."""
    from app import shelves as _sh
    from app.account_memory import queue_turn
    if not req.user_id:
        raise HTTPException(401, "API key required")
    req.kind = _sh.normalize_kind(req.kind) or ""
    if not req.kind:
        raise HTTPException(422, "kind must be an English slug (a-z, 0-9, '-'); recommended: " + ", ".join(_sh.DEFAULT_KINDS))
    if len(req.text) > 400_000:
        raise HTTPException(413, "text too large (max 400k chars)")
    parts = _sh.chunk(req.kind, req.text, req.path, req.version, req.sender, req.date, req.title)[:300]
    ids = []
    for header, body in parts:
        eid = _sh.chunk_id(req.user_id, req.kind, req.project, header, body)
        if req.critical:
            body = body + "\n>>> " + req.critical
        queue_turn("/data/skv/metadata_store", req.user_id, eid, header, body, source=req.source or req.kind, topic=req.title or req.path or header[:80])
        ids.append(eid)
    _sh.tag(req.user_id, ids, req.kind, req.source, req.project, req.shelf_description)
    return {"status": "ok", "kind": req.kind, "source": req.source, "project": req.project, "chunks": len(ids), "event_ids": ids[:50]}

async def shelf_rename(req: ShelfRenameRequest):
    """Rename a shelf, or merge it into an existing shelf (same call)."""
    from app import shelves as _sh
    if not req.user_id:
        raise HTTPException(401, "API key required")
    try:
        return {"status": "ok", **_sh.rename(req.user_id, req.from_shelf, req.to_shelf, req.description)}
    except ValueError as e:
        raise HTTPException(422, str(e))

async def list_shelves(user_id: str = ""):
    """How much is on each shelf (kind / source / project)."""
    from app import shelves as _sh
    if not user_id:
        raise HTTPException(401, "API key required")
    return {"shelves": _sh.counts(user_id)}

async def add_calendar(req: CalendarRequest):
    import sqlite3
    name = "".join(c for c in req.user_id if c.isalnum() or c in "_-")
    path = f"/data/skv/metadata_store/{name}.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS agent_calendar (id INTEGER PRIMARY KEY, user_id TEXT, date TEXT, title TEXT, kind TEXT, status TEXT, created_at TEXT)")
    conn.execute("INSERT INTO agent_calendar (user_id, date, title, kind, status, created_at) VALUES (?,?,?,?,?,datetime('now'))",
                 (req.user_id, req.date, req.title[:200], req.kind, "open"))
    conn.commit(); conn.close()
    return {"status": "ok"}

async def list_calendar(user_id: str, limit: int = 10):
    import sqlite3
    name = "".join(c for c in user_id if c.isalnum() or c in "_-")
    path = f"/data/skv/metadata_store/{name}.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS agent_calendar (id INTEGER PRIMARY KEY, user_id TEXT, date TEXT, title TEXT, kind TEXT, status TEXT, created_at TEXT)")
    rows = conn.execute("SELECT date, title, kind FROM agent_calendar WHERE status='open' ORDER BY date LIMIT ?", (limit,)).fetchall()
    conn.close()
    return {"items": [{"date": r[0], "title": r[1], "kind": r[2]} for r in rows]}
