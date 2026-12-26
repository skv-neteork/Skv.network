import os
import re
"""SKV v7 API: memory: recall (/memory), remember, events, shelves, search, deep recall, forget, calendar.
Split from v7_router.py with behavior unchanged; shared helpers and state come from v7_core."""
from app.routers import v7_core as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})

@router.post("/vectors/process")
async def trigger_vectorization(request: Request):
    """Owner-only: embed any events still missing a vector (same path as the 60s batch)."""
    if not _is_owner(_request_user(request)):
        raise HTTPException(status_code=403, detail="owner only")
    from app import account_memory as _am, semantic as _sem
    def _run():
        with _am._batch_lock:
            return _sem.build_pending_all(force=True)
    count = await asyncio.to_thread(_run)
    return {"status": "ok", "model": _sem.active_tag(), "vectors_created": count}


@router.post("/embed")
async def embed_texts(request: Request):
    """In-process FastEmbed on skv_api only. MCP uses this so it never loads model weights."""
    client_host = (request.client.host if request.client else "") or ""
    is_direct_loopback = (
        client_host in ("127.0.0.1", "::1", "localhost")
        and not request.headers.get("x-forwarded-for")
        and not request.headers.get("x-real-ip")
        and request.headers.get("x-skv-internal-embed") == "1"
    )
    if not is_direct_loopback and not _request_user(request):
        raise HTTPException(status_code=401, detail="auth required")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    raw_texts = body.get("texts")
    if raw_texts is None:
        raw_texts = []
    if not isinstance(raw_texts, list):
        raise HTTPException(status_code=422, detail="texts must be a list")
    if len(raw_texts) > 64:
        raise HTTPException(status_code=422, detail="at most 64 texts per chunk")
    from app import semantic as _sem

    active = _sem.active_tag()
    req_tag = str(body.get("tag") or "").strip()
    if req_tag and req_tag != active:
        raise HTTPException(status_code=422, detail="unsupported model tag; active tag is %s" % active)
    try:
        batch_size = max(1, min(64, int(body.get("batch_size") or 16)))
    except (TypeError, ValueError):
        batch_size = 16
    if not raw_texts:
        return {"status": "ok", "tag": active, "vectors": []}
    texts = [str(t or "")[:1000] for t in raw_texts]

    def _run():
        return _sem.embed_local(texts, tag=active, batch_size=batch_size)

    vecs = await asyncio.to_thread(_run)
    return {"status": "ok", "tag": active, "vectors": vecs.tolist()}

@router.post("/cache/clear")
async def clear_search_cache(buffer: ChronoBufferV77Ultimate = Depends(get_memory_buffer)):
    """Clear search cache and reload buffer"""
    global _search_cache
    with _cache_lock:
        _search_cache.clear()
    
    # Reload buffer from disk
    buffer.persistence.load()
    
    return {
        "status": "ok",
        "message": "Cache cleared and buffer reloaded",
        "personal_active": int(np.sum(buffer.personal_active_mask[:buffer.personal_current_size])),
        "shared_active": int(np.sum(buffer.shared_active_mask[:buffer.shared_current_size]))
    }


from app.routers.v7.memory_guardian_l1 import _guardian_l1_memory_impl

from app.routers.v7.memory_search_ep import _search_endpoint_impl, search_by_date

@router.post("/event/write", status_code=status.HTTP_201_CREATED)
async def write_event(req: EventWriteRequest):
    try:
        import sqlite3
        db_name = req.user_id.replace("@", "").replace(".", "")
        conn = sqlite3.connect(f"/data/skv/metadata_store/{db_name}.db", timeout=30)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO event_metadata (event_id, time_str, essence, raw_dialogue, status, messages_count, links_json, topics_json, subject, action, object, metric_value) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (f"{req.user_id}::{req.session_id}", datetime.now().strftime("%Y-%m-%d %H:%M"), req.topic or req.query[:100],
                    f"Q: {req.query}\nA: {req.response}", "active", 1, "[]", "[]", "", "", "", 0))
        conn.commit()
        conn.close()
        try:
            from app.account_memory import queue_turn
            queue_turn("/data/skv/metadata_store", req.user_id, f"{req.user_id}::{req.session_id}", req.query, req.response, source="agent", topic=req.topic or "")
        except Exception as exc:
            print(f"[memory] agent queue skipped: {exc}", flush=True)
        return {"status": "ok", "event_id": f"{req.user_id}::{req.session_id}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/memory/summarize", status_code=status.HTTP_201_CREATED)
async def store_summary(req: SummarizeRequest):
    try:
        import sqlite3
        db_name = req.user_id.replace("@", "").replace(".", "")
        conn = sqlite3.connect(f"/data/skv/metadata_store/{db_name}.db", timeout=30)
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS summary_l1
            (session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT,
             summary_json TEXT, message_count INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        cur.execute("INSERT OR REPLACE INTO summary_l1 (session_id, user_id, topic, summary_text, message_count) VALUES (?,?,?,?,?)",
                   (req.session_id, req.user_id, req.topic, req.summary_text, req.message_count))
        conn.commit()
        conn.close()
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/memory/map", status_code=status.HTTP_200_OK)
async def update_memory_map(req: MapUpdateRequest):
    try:
        import sqlite3
        db_name = req.user_id.replace("@", "").replace(".", "")
        conn = sqlite3.connect(f"/data/skv/metadata_store/{db_name}.db", timeout=30)
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS summary_l2
            (user_id TEXT PRIMARY KEY, map_json TEXT, session_count INTEGER,
             last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        cur.execute("INSERT OR REPLACE INTO summary_l2 (user_id, session_count) VALUES (?,?)",
                   (req.user_id, req.session_count))
        conn.commit()
        conn.close()
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/agent/batch_flush", status_code=status.HTTP_202_ACCEPTED)
async def agent_batch_flush(req: BatchFlushRequest):
    import sqlite3
    db_name = req.user_id.replace("@", "").replace(".", "")
    conn = sqlite3.connect(f"/data/skv/metadata_store/{db_name}.db", timeout=30)
    cur = conn.cursor()
    if req.batch_logs:
        text = "\n".join([f"Q: {log.get('q','')}\nA: {log.get('a','')}" for log in req.batch_logs])
        cur.execute("INSERT OR REPLACE INTO event_metadata (event_id, time_str, essence, raw_dialogue, status, messages_count, links_json, topics_json, subject, action, object, metric_value) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (f"{req.user_id}::{req.session_id}", req.query or "batch", text, "active", len(req.batch_logs)))
        conn.commit()
    conn.close()
    return {"status": "batch_accepted", "logs_saved": len(req.batch_logs)}


@router.get("/agent/memory")
async def agent_get_memory(query: str, key: str = "", user_id: str = "", top_k: int = 5, authorization: str = Header(None),
                           view: str = "", session_id: str = "", start: bool = False, probe: bool = False,
                           interact: bool = False, format: str = "", focus_event_id: str = ""):
    """Read fallback for weak agents. Key in the query, same result as POST."""
    if not user_id and key:
        user_id = _user_from_key(key)
    if not user_id:
        raise HTTPException(401, "key or user_id required")
    body = MemoryRequest(user_id=user_id, query_text=query, top_k=max(1, min(top_k, 10)), view=view or None,
                         session_id=session_id or None, start=start, probe=probe, interact=interact,
                         format=format or ("text" if (view or _default_view()) == "agent" else None), focus_event_id=focus_event_id or None)
    return await guardian_l1_memory(body, get_memory_buffer(), authorization)

@router.get("/memory/start")
async def memory_start(user_id: str = "", session_id: str = "", query: str = "", format: str = "text",
                       interact: bool = False, authorization: str = Header(None)):
    """First-request pack (memory map + raw/L1/L2 windows + compact constitution) for any agent that can GET."""
    from app import memory_v2 as _mv2
    if not _mv2.enabled():
        raise HTTPException(404, "memory v2 disabled")
    if not user_id:
        raise HTTPException(401, "API key required")
    body = MemoryRequest(user_id=user_id, query_text=query or None, view="agent", session_id=session_id or None,
                         start=True, interact=interact, format=format or "text")
    return await guardian_l1_memory(body, get_memory_buffer(), authorization)


@router.get("/memory/settings")
async def memory_settings_get(user_id: str = ""):
    from app import memory_v2 as _mv2
    if not user_id:
        raise HTTPException(401, "API key required")
    cfg = _mv2.config()
    return {"budgets": _mv2.resolve_budgets(user_id, {}), "user": _mv2.user_settings(user_id),
            "defaults": cfg["budgets"], "caps": cfg["caps"]}


@router.post("/memory/settings")
async def memory_settings_set(req: MemorySettingsRequest):
    """Per-user default budgets (tokens). The server cap still applies."""
    from app import memory_v2 as _mv2
    if not req.user_id:
        raise HTTPException(401, "API key required")
    return {"status": "ok", "budgets": _mv2.save_user_budgets(req.user_id, req.budgets)}


@router.post("/memory/lens")
async def memory_lens(req: MemoryLensRequest):
    """Light follow-up: episodes for a query, or expand one episode with focus_event_id. No step bump."""
    from app import memory_v2 as _mv2
    from app import memory_v2_lens as _mvl
    if not req.user_id:
        raise HTTPException(401, "API key required")
    q = req.query_text or req.query
    if not q and not req.focus_event_id:
        raise HTTPException(422, "query_text or focus_event_id required")
    try:   # lazy schema migration for accounts created before shelves (kind/source/project)
        from app import shelves as _shm
        _shm.ensure_user_db(req.user_id)
    except Exception as _e:
        print(f"[shelves] ensure skipped: {_e}", flush=True)
    b = _mv2.resolve_budgets(req.user_id, {"lens": req.budget_lens})["lens"]
    out = _mvl.lens(req.user_id, q, budget=b, focus_event_id=req.focus_event_id, radius=req.radius, offset=req.offset,
                    kind=req.kind, source=req.source, project=req.project)
    out["budget"] = {"lens": b}
    return _mv2.mask_obj(out)


@router.get("/memory/profile")
async def memory_profile_get(user_id: str = ""):
    from app import memory_v2_windows as _mvw
    if not user_id:
        raise HTTPException(401, "API key required")
    return _mvw.get_profile(user_id)


@router.post("/memory/profile")
async def memory_profile_set(req: MemoryProfileRequest):
    """Merge into the user profile used by the memory map (who, projects, prefs). Nothing is deleted."""
    from app import memory_v2_windows as _mvw
    if not req.user_id:
        raise HTTPException(401, "API key required")
    return {"status": "ok", "profile": _mvw.merge_profile(req.user_id, who=req.who, projects=req.projects, prefs=req.prefs)}


@router.get("/memory/l2/blocks")
async def memory_l2_blocks(user_id: str = "", limit: int = 50):
    from app import memory_v2_windows as _mvw
    if not user_id:
        raise HTTPException(401, "API key required")
    return {"blocks": _mvw.list_l2_blocks(user_id, max(1, min(limit, 200)))}



from app.routers.v7.memory_events import (
    get_event_detail, shelf_ingest, shelf_rename, list_shelves, add_calendar, list_calendar,
)
get_event_detail = router.get("/event/{event_id}")(get_event_detail)


search_by_date = router.post("/memory/search/date")(search_by_date)


from app.routers.v7.memory_remember import (
    _REM_IDEM, _REM_IDEM_TTL, _fallback_mask, remember, remember_route,
)





remember_route = router.post("/remember")(remember_route)




@router.post("/memory/forget/preview")
async def forget_preview(req: ForgetPreviewRequest):
    """Step 1: list what would be forgotten. Nothing changes. Confirm with the returned token."""
    import json as _json, secrets, time as _t
    if not req.user_id:
        raise HTTPException(401, "API key required")
    conn = _forget_db(req.user_id)
    try:
        lim = max(1, min(req.limit, 200))
        own = req.user_id + "::%"
        if req.mode == "shelf":
            if not (req.kind or req.source or req.project):
                raise HTTPException(422, "kind, source or project required for mode=shelf")
            from app import shelves as _sh
            rows = _sh.select_ids(req.user_id, req.kind or None, req.source or None, req.project or None, lim)
        elif req.mode == "event":
            ids = [i for i in req.event_ids if i.startswith(req.user_id + "::")][:lim]
            rows = conn.execute("SELECT event_id, time_str, substr(raw_dialogue,1,160) FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall() if ids else []
        elif req.mode == "topic":
            if not req.query.strip():
                raise HTTPException(422, "query required")
            rows = conn.execute("SELECT event_id, time_str, substr(raw_dialogue,1,160) FROM event_metadata WHERE event_id LIKE ? AND (essence = ? OR raw_dialogue LIKE ?) LIMIT ?",
                                (own, req.query, "%[" + req.query + "]%", lim)).fetchall()
        else:
            if len(req.query.strip()) < 3:
                raise HTTPException(422, "query of 3+ characters required")
            rows = conn.execute("SELECT event_id, time_str, substr(raw_dialogue,1,160) FROM event_metadata WHERE event_id LIKE ? AND raw_dialogue LIKE ? LIMIT ?",
                                (own, "%" + req.query + "%", lim)).fetchall()
        token = "fg_" + secrets.token_hex(12)
        conn.execute("INSERT INTO forget_requests (token, ids_json, created) VALUES (?,?,?)", (token, _json.dumps([r[0] for r in rows]), _t.time()))
        conn.commit()
    finally:
        conn.close()
    return {"status": "preview", "count": len(rows), "items": [{"event_id": r[0], "time": r[1], "preview": r[2]} for r in rows],
            "confirm": {"POST": "/api/v7/memory/forget/confirm", "token": token, "user_confirmed": True, "expires_in_s": FORGET_TTL_S, "single_use": True},
            "ask_user": "Show the user these items and say: '" + FORGET_WARNING + "' Ask for an explicit yes. Call confirm only after the user explicitly says yes.",
            "warning": FORGET_WARNING,
            "retention_days": FORGET_RETENTION_S // 86400,
            "purge_at": _purge_at(_t.time()) + " if confirmed now",
            "for_agent": "Never auto-confirm. Never confirm in the same turn as the preview without the user's explicit yes.",
            "note": "Nothing is deleted yet."}


@router.post("/memory/forget/confirm")
async def forget_confirm(req: ForgetConfirmRequest):
    """Step 2: move the previewed turns to the archive table event_forgotten."""
    return _forget_apply(req)


@router.post("/memory/forget/restore")
async def forget_restore(req: ForgetConfirmRequest):
    """Undo a confirmed forget with the same token, within 30 days (then the archive is purged)."""
    return _forget_apply(req, restore=True)


shelf_ingest = router.post("/shelf/ingest")(shelf_ingest)


shelf_rename = router.post("/shelf/rename")(shelf_rename)


list_shelves = router.get("/shelves")(list_shelves)

@router.post("/memory/dig")
async def memory_dig(req: DigRequest):
    """Third look. Server scans stored text. No cheap model on the whole archive."""
    import sqlite3
    words = [w.strip(".,!?;:\"'") for w in (req.query or req.query_text).split() if len(w) > 3]
    common = {"killed", "who", "what", "where", "when", "this", "that", "with", "from", "have", "book", "call"}
    rare = [w for w in words if w.lower() not in common] or words[:2]
    name = "".join(c for c in req.user_id if c.isalnum() or c in ("_", "-"))
    found = []
    path = f"/data/skv/metadata_store/{name}.db"
    try:
        conn = sqlite3.connect(path)
        for word in rare[:4]:
            like = "%" + word + "%"
            for row in conn.execute("SELECT event_id, substr(raw_dialogue,1,180) FROM event_metadata WHERE raw_dialogue LIKE ? LIMIT 3", (like,)):
                found.append({"event_id": row[0], "preview": row[1], "word": word, "open": "/api/v7/event/" + row[0]})
            try:
                for row in conn.execute("SELECT session_id, summary_text, topic FROM summary_l1 WHERE summary_text LIKE ? LIMIT 3", (like,)):
                    found.append({"event_id": "l1:" + (row[0] or ""), "preview": row[1], "word": word, "topic": row[2], "open": "memory_dig(focus_id=l1:" + (row[0] or "") + ")"})
            except Exception:
                pass
            try:
                for row in conn.execute("SELECT id, text FROM summary_l2_blocks WHERE text LIKE ? LIMIT 2", (like,)):
                    found.append({"event_id": "l2:" + str(row[0]), "preview": row[1][:400], "word": word, "open": "memory_dig(focus_id=l2:" + str(row[0]) + ")"})
            except Exception:
                pass
            try:
                from app import archive_recall as _arc
                for a in _arc.search_conn(conn, word, limit=2):
                    found.append({"event_id": a["event_id"], "preview": a["snippet"][:180], "word": word, "open": "/api/v7/event/" + a["event_id"], "note": "archived"})
            except Exception:
                pass
        conn.close()
    except Exception as exc:
        return {"status": "empty", "reason": str(exc), "found": []}
    from app import memory_v2 as _mv2
    return _mv2.mask_obj({"status": "ok" if found else "not_found", "query": req.query, "why": req.why, "found": found[:8], "note": "Server scan only. Do not invent a fact if found is empty."})

@router.post("/memory/source")
async def memory_source(req: DigRequest, request: Request):
    """Open an L1/L2 summary, critical fact or board item by id (query=<id>) with its source events.
    query="index" returns the compact id list."""
    from app import shelves as _shv, source_links as _sl, memory_v2 as _mv2
    uid, chain = _key_line(request, req.user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    c = _shv.connect(uid)
    try:
        q = (req.query or req.query_text or "").strip()
        if q.startswith("prof:"):
            from app import profile as _prof
            out = _prof.dig(uid, q, chain_id=chain)
        else:
            out = {"index": _sl.short_index(c, user_id=uid, chain_id=chain)} if q == "index" else _sl.resolve(c, q, user_id=uid, chain_id=chain)
    finally:
        c.close()
    return _mv2.mask_obj(out)


from pydantic import BaseModel
from typing import Any, Optional


class ProfilePrecheck(BaseModel):
    user_id: str
    profile: Optional[Any] = None
    profile_review: Optional[Any] = None
    has_l2: bool = False


@router.post("/profile/precheck")
def profile_precheck(req: ProfilePrecheck, request: Request):
    """Validate profile ops / profile_review before the wrapper reserves a seal. Writes nothing."""
    from app import profile as _prof
    uid, chain = _key_line(request, req.user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    return _prof.precheck(uid, req.profile, req.profile_review, req.has_l2, chain_id=chain)


@router.get("/profile/relevant")
def profile_relevant(request: Request, user_id: str = "", q: str = "", answer: str = "", session: str = "", compact: str = "", diet: str = "", active_project: str = ""):
    """Profile rows relevant to this turn (<=5 rows / 800 B), open profile duties, advisory profile_warning."""
    from app import profile as _prof
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    proj = (active_project or "").strip()
    if not proj and session:
        try:
            from app import board as _b
            proj = _b.session_project(uid, session[:80]) or ""
        except Exception:
            proj = ""
    return _prof.relevant(uid, q[:2000], answer[:4000], session[:80], bool(compact), bool(diet), active_project=proj, chain_id=chain)


@router.get("/profile/block")
def profile_block(request: Request, user_id: str = ""):
    """step_zero page 1 PROFILE block (<=1.5 KB)."""
    from app import profile as _prof
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    return {"block": _prof.block(uid, chain_id=chain), "enabled": _prof.enabled(uid)}


@router.get("/profile/export")
def profile_export(request: Request, user_id: str = ""):
    """All profile rows (any status) + change log of this account."""
    from app import profile as _prof, memory_v2 as _mv2
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    return _mv2.mask_obj(_prof.export(uid, chain_id=chain))

@router.post("/technical")
async def technical(req: TechnicalRequest):
    """Hidden channel. Same call as the user reply, not shown to the person."""
    body = RememberRequest(user_id=req.user_id, l1_summary=req.l1_summary, l2_map=req.l2_map, topic=req.topic, duty="cube_nothing", duty_reason="technical")
    saved = await remember(body)
    if req.link_src and req.link_dst:
        import sqlite3
        db = "/data/skv/metadata_store/" + "".join(c for c in req.user_id if c.isalnum() or c in "_-") + ".db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE IF NOT EXISTS event_links (src TEXT, dst TEXT, kind TEXT, created_at TEXT, PRIMARY KEY (src, dst, kind))")
        conn.execute("INSERT OR REPLACE INTO event_links (src, dst, kind, created_at) VALUES (?,?,?,datetime('now'))", (req.link_src, req.link_dst, "topic"))
        conn.commit(); conn.close()
        saved.setdefault("saved", []).append("link")
    return saved


@router.get("/start")
async def start_page():
    from fastapi.responses import HTMLResponse
    return HTMLResponse("""<!doctype html><meta charset="utf-8"><title>SKV start</title>
<body style="font-family:sans-serif;max-width:640px;margin:40px auto;line-height:1.5">
<h1>После регистрации</h1>
<ol>
<li>Открой чат и подтверди почту. Ключ sk_ появится в профиле.</li>
<li>Положи ключ в настройку своего агента, не в текст чата.</li>
<li>Дай агенту ссылку https://skv.network/api/v7/agent/start и попроси настроить SKV под твою модель.</li>
<li>В новом чате он сам начнёт с карты, step 0.</li>
</ol>
<p><a href="/chat">К чату</a></p>
</body>""")

add_calendar = router.post("/calendar")(add_calendar)

list_calendar = router.get("/calendar")(list_calendar)

@router.get("/agent/remember")
async def agent_get_remember(key: str, query: str = "", response: str = "", topic: str = "", critical: str = "", l1_summary: str = "", ts: str = "", occurred_at: str = ""):
    user_id = _user_from_key(key)
    return await remember(RememberRequest(user_id=user_id, query=query, response=response, topic=topic, critical=critical, l1_summary=l1_summary, ts=ts, occurred_at=occurred_at))


@router.post("/recall/deep")
async def deep_recall_start(req: DeepRecallRequest):
    """Start a deep scan across all shelves. Returns job_id at once; poll GET /recall/deep/{job_id}."""
    import secrets as _s
    if not req.user_id:
        raise HTTPException(401, "API key required")
    if len(req.topic.strip()) < 2:
        raise HTTPException(422, "topic required")
    now = _time.time()
    with _DEEP_LOCK:
        for k in [k for k, v in _DEEP_JOBS.items() if now - v["created"] > _DEEP_TTL_S]:
            _DEEP_JOBS.pop(k, None)
        running = sum(1 for v in _DEEP_JOBS.values() if v["owner"] == req.user_id and v["status"] in ("queued", "running"))
        if running >= 3:
            raise HTTPException(429, "too many deep recall jobs running")
        job_id = "dr_" + _s.token_hex(10)
        _DEEP_JOBS[job_id] = {"owner": req.user_id, "status": "queued", "created": now, "topic": req.topic, "partial": None, "final": None}
    threading.Thread(target=_deep_scan, args=(job_id, req.user_id, req.topic, max(10, min(req.limit, 300))), daemon=True).start()
    return {"job_id": job_id, "status": "queued", "poll": f"/api/v7/recall/deep/{job_id}"}


@router.get("/recall/deep/{job_id}")
async def deep_recall_get(job_id: str, user_id: str = ""):
    if not user_id:
        raise HTTPException(401, "API key required")
    job = _DEEP_JOBS.get(job_id)
    if not job or job["owner"] != user_id:
        raise HTTPException(404, "job not found")
    out = {"job_id": job_id, "status": job["status"], "topic": job["topic"]}
    if job["status"] == "done":
        out["result"] = job["final"]
    elif job["status"] == "error":
        out["error"] = job.get("error")
    else:
        out["partial"] = job["partial"]
    return out


from pydantic import BaseModel
from typing import Optional

class BoardRequest(BaseModel):
    user_id: str = ""
    id: str = ""
    item_id: str = ""
    action: str = "add"
    text: str = ""
    title: str = ""
    kind: str = ""
    priority: Optional[int] = None
    parent_id: str = ""
    waiting_for: str = ""
    result: str = ""
    event_id: str = ""
    status: str = ""
    key: str = ""   # idempotency key (e.g. source ev id): a second add with the same key is a no-op
    agent_token: str = ""
    session_id: str = ""
    expected_rev: Optional[int] = None
    author_kind: str = ""
    project: str = ""
    override: bool = False
    pin: Optional[bool] = None
    ttl: str = ""
    expires_at: str = ""
    ops: Optional[list] = None


def _room_actor(request, user_id, agent_token, session_id):
    """Server actor from agent_token. Empty when this key has never called identify."""
    if not agent_token:
        return "", "agent", "", ""
    try:
        from app.room.bridge import gate, lookup_key, open_account
        auth = request.headers.get("authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.headers.get("x-api-key") or "")
        info = lookup_key(token) if token else None
        if not info:
            return "", "agent", "", ""
        if user_id and info["user_id"] and user_id.lower() != info["user_id"].lower():
            return "", "agent", "", ""
        conn = open_account(info)
        try:
            who = gate(info, conn, agent_token, session_id or "mcp")
        finally:
            conn.close()
        if isinstance(who, dict) and who.get("error") == "IDENTIFY_REQUIRED":
            raise HTTPException(428, "IDENTIFY_REQUIRED")
        if isinstance(who, dict) and who.get("ok"):
            return who.get("actor_id") or "", ("human" if who.get("role") == "human" else "agent"), info.get("chain_id") or "", info.get("key_id") or ""
    except HTTPException:
        raise
    except Exception as exc:
        print("[room] board actor skipped: %s" % type(exc).__name__, flush=True)
    return "", "agent", "", ""


@router.post("/board")
def board_edit(req: BoardRequest, request: Request):
    """Pinned board: add|add_subtask|update|start|block|done|park|reopen|remove|claim|release (+ old edit|progress|undo|important|unimportant).
    Fields: title, text, priority 1..3, parent_id, waiting_for, result (required for done), event_id (default: latest turn).
    claim needs agent_token when the key has more than one agent."""
    from app import board as _board
    from app.room.claims import ClaimConflict
    if not req.user_id:
        raise HTTPException(401, "API key required")
    key_uid, key_chain = _key_line(request, req.user_id)
    uid = key_uid or req.user_id
    actor_id, author_kind, chain_id, key_id = _room_actor(request, uid, req.agent_token, req.session_id)
    chain_id = chain_id or key_chain
    if req.author_kind == "human":
        author_kind = "human"
    try:
        return {"status": "ok", **_board.act(uid, req.id or req.item_id, req.action, req.text, req.kind, req.title,
                                              req.priority, req.parent_id, req.waiting_for, req.result, req.event_id, req.status, req.key,
                                              actor_id, None if req.expected_rev is None else req.expected_rev, author_kind, chain_id, key_id, project=req.project,
                                              session_id=req.session_id or "", override=bool(req.override), pin=req.pin,
                                              ttl=req.ttl or "", expires_at=req.expires_at or "", ops=req.ops)}
    except ClaimConflict as e:
        raise HTTPException(409, "409 claimed_by=%s" % e.owner)
    except KeyError as e:
        raise HTTPException(404, f"board item not found: {e}")
    except ValueError as e:
        raise HTTPException(422, str(e))


def _key_line(request, user_id: str = ""):
    """Server owner and this key's memory line. The body cannot choose either."""
    from app import api_keys as _ak
    uid = (_request_user(request) or user_id or "").strip()
    token = ""
    try:
        auth = request.headers.get("authorization") or ""
        xkey = request.headers.get("x-api-key") or ""
    except Exception:
        auth, xkey = "", ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif xkey:
        token = xkey.strip()
    info = _ak.chain_for_token(token) if token else None
    if not info:
        return uid, ""
    owner, chain = (info[0] or ""), (info[1] or "")
    if uid and owner and uid.lower() != owner.lower():
        return uid, ""
    return (owner or uid), chain


def _access_view(uid: str, chain: str) -> dict:
    from app import access_registry as _ar
    from app import shelves as _sh
    if not chain:
        return {"records": [], "count": 0, "ids": [], "omitted": [], "absent": "no_line",
                "text": _ar.NO_LINE, "permission": "listing is not permission to act"}
    conn = _sh.connect(uid)
    try:
        rows = _ar.list_line(conn, uid, chain)
    finally:
        conn.close()
    if not rows:
        return {"records": [], "count": 0, "ids": [], "omitted": [], "absent": "empty",
                "text": _ar.NOTE + "\n" + _ar.EMPTY_LINE, "permission": "listing is not permission to act"}
    return {"records": rows, "count": len(rows), "ids": [r["access_id"] for r in rows], "omitted": [],
            "absent": "", "text": _ar.render_records(rows), "permission": "listing is not permission to act"}


@router.get("/map/query")
def map_query_get(request: Request, user_id: str = "", project: str = "", q: str = "", depth: int = 1, include_archived: bool = False):
    """T89 project map: compact skeleton, or node + 1..2 hop neighbors."""
    from app import project_map as _pm
    uid, _chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    try:
        d = max(1, min(int(depth or 1), 2))
    except (TypeError, ValueError):
        d = 1
    return _pm.query_uid(uid, project or "inbox", q=q or "", depth=d, include_archived=bool(include_archived))


@router.post("/map/query")
async def map_query_post(request: Request):
    from app import project_map as _pm
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    uid, _chain = _key_line(request, payload.get("user_id") or "")
    if not uid:
        raise HTTPException(401, "API key required")
    try:
        d = max(1, min(int(payload.get("depth") or 1), 2))
    except (TypeError, ValueError):
        d = 1
    return _pm.query_uid(
        uid,
        payload.get("project") or "inbox",
        q=payload.get("q") or "",
        depth=d,
        include_archived=bool(payload.get("include_archived")),
    )


@router.get("/board")
def board_get(request: Request, user_id: str = "", history: int = 0, status: str = "", project: str = ""):
    from app import board as _board
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    all_items = _board.items(uid, include_closed=True)
    its = _board.for_line(all_items, chain, uid=uid)
    if status:
        its = [i for i in its if i.get("status") in status.split(",")]
    if project:
        _proj = project.strip().lower()
        its = [i for i in its if (i.get("project") or "inbox").strip().lower() == _proj]
    out = {"items": its, "text": _board.render(uid, 2000, chain, project=project, status=status), "statuses": list(_board.STATUSES),
           "actions": list(_board.ACTIONS), "accesses": _access_view(uid, chain)}
    _hint = _board.cross_chain_project_hint(all_items, its, project)
    if _hint:
        out["hint"] = _hint
    if history:
        out["history"] = _board.history(uid, min(history, 200), chain_id=chain or None)
    return out


@router.get("/board/relevant")
def board_relevant(request: Request, user_id: str = "", q: str = "", answer: str = "", n: int = 3):
    """Up to n open tasks relevant to q (+answer) and a close hint when answer reads like completion."""
    from app import board as _board
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    return _board.relevant(uid, q[:2000], answer[:4000], max(1, min(n, 5)), chain_id=chain or None)


@router.get("/cube_harvest/due")
def cube_harvest_due(user_id: str = "", where: str = "step_zero"):
    """Periodic cube-harvest reminder for step_zero/turn (empty when not due)."""
    from app import cube_harvest as _ch
    if not user_id:
        raise HTTPException(401, "API key required")
    return _ch.due(user_id, "step_zero" if where != "turn" else "turn")


@router.get("/board/focus")
def board_focus(request: Request, user_id: str = ""):
    """Tasks in progress, tasks waiting, and this key's access registry."""
    from app import board as _board
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    out = _board.focus(uid, chain_id=chain)
    out["accesses"] = _access_view(uid, chain)
    return out


class AccessRegistryRequest(BaseModel):
    user_id: str = ""
    action: str = "add"   # add | check. delete is refused.
    access_id: str = ""
    service: str = ""
    purpose: str = ""
    locator: str = ""
    scope: str = ""
    basis: str = ""
    status: str = ""


@router.post("/board/accesses")
def board_accesses(req: AccessRegistryRequest, request: Request):
    """Add or check one access row. owner and memory line come from the API key."""
    from app import access_registry as _ar
    from app import shelves as _sh
    uid, chain = _key_line(request, req.user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    action = (req.action or "add").strip().lower()
    if action in ("delete", "remove", "clear"):
        raise HTTPException(403, "an agent cannot delete access registry rows; a server administrator can remove the table")
    if not chain:
        raise HTTPException(422, "this key has no memory line")
    conn = _sh.connect(uid)
    try:
        if action == "add":
            row = _ar.add(conn, uid, chain, service=req.service, purpose=req.purpose,
                          locator=req.locator, scope=req.scope, basis=req.basis)
        elif action == "check":
            row = _ar.check(conn, uid, chain, req.access_id, req.status, req.basis)
        else:
            raise HTTPException(422, "action must be add or check")
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except KeyError:
        raise HTTPException(404, "access row not on this memory line")
    except ValueError as e:
        raise HTTPException(422, str(e))
    finally:
        conn.close()
    return {"ok": True, "access": row, "ref": _ar.task_ref(row["access_id"])}


class RecallLaterRequest(BaseModel):
    user_id: str = ""
    query: str = ""
    search_as: Any = None   # optional: agent statement forms (list or "a | b"), base language; 2026-11-02
    since: str = ""         # exact MSK day, YYYY-MM-DD; one side alone is that day
    until: str = ""
    date: str = ""          # YYYY-MM-DD, that MSK day ±1; ignored when since or until is set
    exclude_event: str = ""  # T84: just-saved turn id, dropped from the evidence


@router.post("/memory/recall_later")
async def recall_later_submit(req: RecallLaterRequest):
    """Delayed recall: cheap on-server agent (5–30 lens steps) writes a sourced report.
    Poll GET /memory/recall_later/{job_id}; also delivered later in /memory as 'remembered'."""
    from app import recall_later as _rl
    if not req.user_id:
        raise HTTPException(401, "API key required")
    try:
        since = (req.since or "").strip()
        until = (req.until or "").strip()
        day = (req.date or "").strip()
        if day and not since and not until:
            from app.search_window import parse as _win_parse
            bounds = _win_parse(date=day)
            since = bounds.get("since") or ""
            until = bounds.get("until") or ""
        jid = _rl.submit(req.user_id, req.query, search_as=req.search_as, since=since or None, until=until or None, exclude_event=req.exclude_event or None)
        return {"status": "queued", "job_id": jid, "poll": f"/api/v7/memory/recall_later/{jid}"}
    except OverflowError as e:
        raise HTTPException(429, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        from app.search_window import WindowError
        if isinstance(e, WindowError):
            raise HTTPException(e.status, e.detail)
        raise


@router.get("/memory/recall_later/{job_id}")
async def recall_later_get(job_id: str, user_id: str = ""):
    """Poll one delayed-recall job: status, progress, and report with sources when done."""
    from app import recall_later as _rl
    if not user_id:
        raise HTTPException(401, "API key required")
    job = _rl.get(user_id, job_id)
    if not job:
        raise HTTPException(404, "job not found")
    out = {"job_id": job["job_id"], "query": job.get("query"), "status": job.get("status"),
           "progress": job.get("progress"), "steps_n": job.get("steps_n"),
           "cost_rub": job.get("cost_rub"), "created_at": job.get("created_at"),
           "ready_at": job.get("ready_at")}
    if job.get("search_as"):
        out["search_as"] = job["search_as"]
    if job.get("status") == "done":
        out["report"] = job.get("report") or {}
        out["lines"] = job.get("lines") or []
        out["expanded"] = job.get("expanded") or []
        if "steps" in job:
            out["steps"] = job.get("steps")
    elif job.get("status") == "error":
        out["error"] = job.get("error")
        out["report"] = job.get("report") or {}
    return out


@router.get("/memory/recall_later")
async def recall_later_list(user_id: str = "", limit: int = 20):
    from app import recall_later as _rl
    if not user_id:
        raise HTTPException(401, "API key required")
    return {"jobs": _rl.jobs(user_id, min(limit, 100))}


@router.get("/memory/on_this_day")
async def on_this_day_get(user_id: str = "", date: str = ""):
    from app import on_this_day as _otd
    from app import memory_v2 as _m
    if not user_id:
        raise HTTPException(401, "API key required")
    cfg = _m.config(); t = _otd.today_for(cfg, date or None, user_id)
    rows = _otd.collect(user_id, t, int(cfg.get("otd_window_days", 1)))
    return {"date": t.isoformat(), "items": rows, "text": _otd.render(t, rows, int(cfg.get("otd_tokens", 300) or 300))}


# ---- targeted cube suggestions (owner t437-t438, 2026-10-24) ----
def _cs_attach(res, query, uid, session_id):
    try:
        from app import cube_suggest as _cs
        sug = _cs.suggest(query or "", uid or "", session_id or "")
        if isinstance(res, dict):
            res["suggested_cubes"] = sug
        elif hasattr(res, "suggested_cubes"):
            res.suggested_cubes = sug
    except Exception as _e:
        print(f"[suggest] skipped: {_e}", flush=True)
    return res


@router.post("/memory")
async def guardian_l1_memory(req: MemoryRequest, buffer: ChronoBufferV77Ultimate = Depends(get_memory_buffer), authorization: str = Header(None)):
    res = await _guardian_l1_memory_impl(req, buffer, authorization)
    return _cs_attach(res, req.query_text, req.user_id, getattr(req, "session_id", "") or "")


@router.post("/search", response_model=SearchResponse)
async def search_endpoint(req: SearchRequest, buffer: ChronoBufferV77Ultimate = Depends(get_memory_buffer), authorization: str = Header(None)):
    res = await _search_endpoint_impl(req, buffer, authorization)
    res = _cs_attach(res, req.query_text, req.user_id, getattr(req, "session_id", "") or "search")
    if isinstance(res, dict):
        try:
            from app.t89_rules import apply_score_floor
            apply_score_floor(res, res.get("results") or [], req.query_text or "")
        except Exception as _e:
            print(f"[search] score floor skipped: {_e}", flush=True)
    return res


# ─── T180: Full Account Memory Export & Google Drive Backup ──────────────────

def _export_db_path(uid: str) -> str:
    from app import account_ids as _ai
    return os.path.join("/data/skv/metadata_store", _ai.account_name(uid) + ".db")


@router.post("/memory/export")
def memory_export_create(request: Request, user_id: str = ""):
    """Build 1 secret-scrubbed ZIP (account-wide for session key, chain-scoped for agent key)."""
    from app import memory_export as _me
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    db_path = _export_db_path(uid)
    if not os.path.exists(db_path):
        raise HTTPException(404, "Account memory database not found")
    return _me.create_export_download(uid, db_path, chain_id=chain or "")


@router.get("/memory/export/{token}")
def memory_export_download(token: str, request: Request, user_id: str = ""):
    """Stream the generated export ZIP via short-lived download token (strictly bound to owner account)."""
    from fastapi.responses import FileResponse
    from app import memory_export as _me
    uid, _chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    rec = _me.resolve_export_download(token, user_id=uid)
    if not rec:
        raise HTTPException(404, "Export link expired or not found")
    return FileResponse(
        rec["zip_path"],
        media_type="application/zip",
        filename=rec["filename"],
        headers={"Cache-Control": "no-store"},
    )


@router.post("/memory/backup/drive")
async def memory_backup_drive(request: Request, user_id: str = ""):
    """Build 1 account-wide (or line-scoped) ZIP and upload to SKV/Backups/ on Google Drive."""
    from app import memory_export as _me
    uid, chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    db_path = _export_db_path(uid)
    if not os.path.exists(db_path):
        raise HTTPException(404, "Account memory database not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    ret = body.get("retention_count") if isinstance(body, dict) else None
    try:
        return _me.backup_to_drive(uid, db_path, chain_id=chain or "", retention_count=ret)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/memory/backup/schedule")
def memory_backup_schedule_get(request: Request, user_id: str = ""):
    from app import memory_export as _me
    uid, _chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    db_path = _export_db_path(uid)
    if not os.path.exists(db_path):
        raise HTTPException(404, "Account memory database not found")
    return _me.get_backup_config(db_path, uid)


@router.post("/memory/backup/schedule")
async def memory_backup_schedule_set(request: Request, user_id: str = ""):
    from app import memory_export as _me
    uid, _chain = _key_line(request, user_id)
    if not uid:
        raise HTTPException(401, "API key required")
    db_path = _export_db_path(uid)
    if not os.path.exists(db_path):
        raise HTTPException(404, "Account memory database not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(422, "JSON body required")
    try:
        return _me.set_backup_config(
            db_path,
            uid,
            cadence=body.get("cadence", "off"),
            retention_count=body.get("retention_count", _me.DEFAULT_RETENTION),
        )
    except ValueError as e:
        raise HTTPException(422, str(e))
