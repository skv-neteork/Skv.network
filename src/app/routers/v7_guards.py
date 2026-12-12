from typing import List, Optional, Any
from pydantic import field_validator
"""SKV v7 API: Guard 1 / constitution: constitution text, Second Look, Guard 2 download, agent prompt and OpenAPI.
Split from v7_router.py with behavior unchanged; shared helpers and state come from v7_core."""
from app.routers import v7_core as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})


@router.get("/agent/prompt")
async def get_agent_prompt():
    """System prompt for Custom GPT / non-MCP agents. Same PROTOCOL step names as MCP."""
    from app.skv_protocol import AGENT_PROMPT, ROLE_LINE
    return {"system_prompt": AGENT_PROMPT, "role": ROLE_LINE, "protocol": "bootstrap→consult→draft→second_look→remember→cube/vote"}

@router.get("/agent/openapi.json")
async def get_agent_tools():
    """OpenAPI schema for function-calling agents (GPT, Claude, DeepSeek)."""
    import json, os
    schema_path = os.path.join(os.path.dirname(__file__), 'openapi_schema.json')
    with open(schema_path, 'r') as f:
        return json.load(f)

@router.get("/constitution")
async def get_constitution_v8():
    """Return constitutional cubes CUBE 00-05."""
    import sqlite3
    conn = sqlite3.connect(SHARED_DB)
    cur = conn.cursor()
    _flt, _args = _const_trusted_sql()
    cur.execute("SELECT cube_id, essence, rules_markdown FROM cubes_new WHERE cube_id LIKE 'cube_const_%' AND "
                + _flt + " ORDER BY cube_id", _args)
    cubes = []
    import re as _re
    latest = {}   # one cube per number: only the newest version (e.g. 05_v9 supersedes 05_v8) is served
    for eid, essence, raw in cur.fetchall():
        cube_num = eid.replace('cube_const_', '').split('_')[0]
        m = _re.search(r"_v(\d+)$", eid)
        ver = int(m.group(1)) if m else -1
        if cube_num not in latest or ver > latest[cube_num][0]:
            latest[cube_num] = (ver, eid, essence, raw)
    for cube_num in sorted(latest):
        _, eid, essence, raw = latest[cube_num]
        cubes.append({
            "id": eid,
            "cube": "CUBE " + cube_num.zfill(2),
            "essence": essence or "",
            "content": raw or "",
            "length": len(raw or "")
        })
    conn.close()
    return {
        "version": "v8.3",
        "cubes_count": len(cubes),
        "cubes": cubes,
        "total_chars": sum(c["length"] for c in cubes)
    }


@router.get("/agent/guardian.py")
async def download_guardian():
    from fastapi.responses import FileResponse
    # Guard 2: local MCP emulator + draft insurance (PROTOCOL-aligned; see app.skv_protocol)
    return FileResponse("/app/app/downloads/skv-guardian2.py", media_type="text/x-python", filename="skv-guardian2.py")

@router.post("/agent/second-look")
async def second_look(req: SecondLookRequest):
    """PROTOCOL step: second_look. PASS needs: (1) this turn saved via /remember first; (2) if the draft states a memory fact, it cites an event id (opened or from this turn's search hits)."""
    import sqlite3
    checks = []
    saved = False
    try:
        step = _duty_step(req.user_id)
        conn = sqlite3.connect(SHARED_DB)
        saved = bool(conn.execute("select 1 from agent_duty where user_id=? and step=? and duty='saved'", (req.user_id, step)).fetchone())
        conn.close()
    except Exception:
        saved = False
    checks.append({"name": "constitution", "ok": saved, "note": "turn saved" if saved else "FAIL: this turn is not saved yet. Save it FIRST with turn (MCP) or POST /api/v7/agent/turn (REST), then second_look again (or use the one-call tool turn)."})
    checks.append({"name": "critical", "ok": not (req.span > 20 and not req.event_id), "note": "span " + str(req.span) + ": one turn is not the whole topic" + ("" if not (req.span > 20 and not req.event_id) else "; FAIL: wide search (span>20) needs event_id of the turn you rely on")})
    checks.append({"name": "creative", "ok": True, "note": "offer one other reading, do not add a new fact"})
    draft = req.draft or ""
    ids = [i for i in ([req.event_id] if req.event_id else []) + list(req.hit_ids or []) if i]
    _short = lambda i: str(i).split("::")[-1].replace("ev:", "")
    cited = [i for i in ids if i in draft or _short(i) in draft]
    if req.event_id:
        ok = req.event_id in draft or _short(req.event_id) in draft or bool(cited)
        note = "draft cites " + ", ".join(cited) if ok else "FAIL: you opened event " + req.event_id + "; cite its id in the draft (e.g. [ev:" + req.event_id + "]) or drop the memory claim"
    elif req.searched:
        ok = True
        note = ("memory searched this turn; draft cites " + ", ".join(cited)) if cited else "memory searched this turn (%d hits); if you state a fact from memory, cite its event id" % len(req.hit_ids or [])
    else:
        ok = True
        note = "no memory search or opened turn this call; do not claim memory facts"
    checks.append({"name": "hallucination", "ok": ok, "note": note})
    ok = all(c["ok"] for c in checks if c["name"] != "creative")
    try:
        from app.t89_rules import second_look_for
        looked = second_look_for(draft, checked_this_turn=bool(saved or req.searched or req.event_id),
                                 const="constitution checks", better="fix the failed check" if not ok else "keep the answer")
    except Exception:
        looked = ""
    return {"status": "pass" if ok else "fail", "checks": checks, "second_look": looked,
            "pass_requires": "1) turn saved via turn (MCP) or /agent/turn (REST) before this call; 2) cite event id for any memory fact",
            "next": "SEAL and output" if ok else "fix the failed checks (see FAIL notes), then call second-look again"}


class TurnRequest(BaseModel):
    user_message: str
    draft: str = ""
    query: str = ""
    session_id: str = "rest"
    duty: str = ""
    duty_reason: str = ""
    task_done: bool = False
    sensitive: List[str] = []
    critical: str = ""
    l1_summary: str = ""
    l2_summary: str = ""
    source_event_ids: Any = []
    user_id: str = ""
    compact: bool = False
    answer: str = ""
    draft_summary: str = Field(default="", description="5-8 words: what you checked, changed or decided, and the result. On the next turn this describes the previous answer and is stored on that event. A long answer without it raises a duty.")
    profile: Optional[Any] = None          # profile ops (list or JSON string)
    profile_review: Optional[Any] = None   # with l2_summary: {"ops":[...]} or {"no_changes":true,"reason":...}
    source: str = ""                       # e.g. guard2_ext:chatgpt -> no L1/L2 duties, server summarises
    second_look: str = ""                  # legacy, ignored. Notes go in note.
    note: str = "-"                        # '-' or a durable decision / done / cancel / update / map / conn
    search_as: Optional[Any] = Field(default=None, description="Required. 3-8 words of what the user MEANS (your interpretation from context: topic, referent of it/this, goal), not a rephrase of the message words. Or exactly - for an ack or filler (ok, thanks, next). Empty is not allowed: the turn is saved, but a short line without this field comes back status=revise with no facts and no seal; resend only search_as. Example: user 'а он сделал?' -> 'Build сделал 40 пропущенных заданий T95'.")

    @field_validator("source_event_ids", mode="before")
    @classmethod
    def _norm_source_ids(cls, v):
        from app.turn_pack import _parse_ids
        return _parse_ids(v)

    @field_validator("search_as", mode="before")
    @classmethod
    def _norm_search_as(cls, v):
        if v is None or v == "" or v == []:
            return None
        from app.turn_context import forms
        got = forms(v)
        return got or None
    agent_token: str = ""
    context_state: str = "normal"
    kind: str = "turn"
    msg_ref: str = ""                      # optional: client ordinal of this user message ("t648u"); lets the server spot answers that went out without turn
    recap: Optional[Any] = None            # optional: [{ref,user,answer}] answers that went out without turn (saved as topic=recap, no seal)
    const_ack: bool = False                # T73: agent read the constitution_manifest
    ack: str = ""                          # T73: ack="const" is the same as const_ack=true
    context_reset: bool = False            # T73: after context compaction, ask for the manifest again
    context_compressed_at: str = ""        # T84: stamp of the last context compression; facts at or after it stay out
    compressed: bool = False               # T84: context was lost; send the desk and older facts again
    used_fact_ids: str = ""                # T84: optional ev ids from the previous turn that helped
    context_compacted: bool = False        # 17e(a): agent lost its own window; reply with a mini step_zero
    last_seal: str = ""                    # 17f: optional. Older than the server's last seal also starts catch-up
    when: Optional[Any] = None             # {since,until} ISO dates, or "-" when time words are only an example. SKV_WHEN off ignores it.
    used_ids: str = ""                     # C8: short ctx ids from the previous turn. SKV_CTX_V2 off ignores it.
    reminder_status: str = ""              # C8: JSON [{id,s}] DONE | SNOOZE(N) | KEEP. SKV_CTX_V2 off ignores it.
    associations: str = ""                 # C8: optional 3-6 words for the vector list. SKV_CTX_V2 off ignores it.
    duty_ack: str = ""                     # close a non-summary debt. cube and vote need duty_reason >= 5
    unsealed_ack: str = ""                 # "all" covers the open msg_ref gap
    urgent_context: str = ""               # "1" returns full facts once per 10 turns
    l1_edit: str = ""                      # agent's own L1 text. The server stitches >>> marks
    l2_edit: str = ""                      # agent's own L2 text. The server stitches >>> marks


def _turn_key(request, k=""):
    a = request.headers.get("authorization") or ""
    if a.lower().startswith("bearer "):
        return a[7:].strip()
    return (k or request.query_params.get("key") or request.headers.get("x-api-key") or "").strip()


def _with_pin(r):
    """CUBE 05 v15 fallback (c): compact pin reminder only when a missed turn was detected (no per-turn payload)."""
    if isinstance(r, dict) and "missed_turns" in (str(r.get("duties") or "") + str(r.get("duty_now") or "")):
        try:
            from app.board import PIN_TURN_SHORT
            r.setdefault("pin", PIN_TURN_SHORT)
        except Exception:
            pass
    return r


@router.post("/agent/turn")
def agent_turn_post(req: TurnRequest, request: Request):
    """REST twin of the MCP tool turn: self-check context, [ev:] id check, save, server seal #NNN·code."""
    from app.rest_turn import turn as _t
    return _with_pin(_t(_turn_key(request), req.user_message, req.draft, req.query, req.session_id, req.duty, req.duty_reason, req.task_done, req.critical, req.l1_summary, req.l2_summary, req.source_event_ids, req.sensitive, req.compact, req.answer, req.draft_summary, req.profile, req.profile_review, source=req.source, second_look=req.second_look, search_as=req.search_as, note=req.note, agent_token=req.agent_token, context_state=req.context_state, kind=req.kind, msg_ref=req.msg_ref, recap=req.recap, const_ack=req.const_ack, ack=req.ack, context_reset=req.context_reset, context_compressed_at=req.context_compressed_at, compressed=req.compressed, used_fact_ids=req.used_fact_ids, context_compacted=req.context_compacted, last_seal=req.last_seal, when=req.when, used_ids=req.used_ids, reminder_status=req.reminder_status, associations=req.associations, duty_ack=req.duty_ack, unsealed_ack=req.unsealed_ack, urgent_context=req.urgent_context, l1_edit=req.l1_edit, l2_edit=req.l2_edit))


@router.get("/agent/turn")
def agent_turn_get(request: Request, q: str = "", draft: str = "", k: str = "", duty: str = "", duty_reason: str = "", task_done: bool = False, critical: str = "", l1_summary: str = "", l2_summary: str = "", source_event_ids: str = "", sensitive: str = "", compact: bool = False, answer: str = "", draft_summary: str = "", profile: str = "", profile_review: str = "", second_look: str = "", note: str = "-", agent_token: str = "", context_state: str = "normal", kind: str = "turn", msg_ref: str = "", recap: str = "", const_ack: bool = False, ack: str = "", context_reset: bool = False, context_compressed_at: str = "", compressed: bool = False, used_fact_ids: str = "", context_compacted: bool = False, last_seal: str = "", when: str = "", used_ids: str = "", reminder_status: str = "", associations: str = "", duty_ack: str = "", unsealed_ack: str = "", urgent_context: str = "", l1_edit: str = "", l2_edit: str = ""):
    """Same as POST /agent/turn for chats that can only open URLs: ?k=KEY&q=USER_MESSAGE&draft=DRAFT."""
    from app.rest_turn import turn as _t
    return _with_pin(_t(_turn_key(request, k), q, draft, "", "rest-get", duty, duty_reason, task_done, critical, l1_summary, l2_summary, [x.strip() for x in source_event_ids.split(",") if x.strip()], [x.strip() for x in sensitive.split("|") if x.strip()], compact, answer, draft_summary, profile or None, profile_review or None, second_look=second_look, note=note, agent_token=agent_token, context_state=context_state, kind=kind, msg_ref=msg_ref, recap=recap or None, const_ack=const_ack, ack=ack, context_reset=context_reset, context_compressed_at=context_compressed_at, compressed=compressed, used_fact_ids=used_fact_ids, context_compacted=context_compacted, last_seal=last_seal, when=when or None, used_ids=used_ids, reminder_status=reminder_status, associations=associations, duty_ack=duty_ack, unsealed_ack=unsealed_ack, urgent_context=urgent_context, l1_edit=l1_edit, l2_edit=l2_edit))


from pydantic import BaseModel as _BM
class SealNextReq(_BM):
    same: bool = False

@router.post("/agent/seal_next")
def agent_seal_next(request: Request, req: SealNextReq = None):
    """Reserve the next per-account seal number (shared counter for MCP + REST turn). Sync def: runs in threadpool (it calls this API)."""
    from app.rest_turn import seal_next as _sn
    return _sn(_turn_key(request), bool(req.same) if req else False)

_FB_HITS = {}
@router.get("/agent/feedback")
async def agent_feedback_get(k: str = "", key: str = "", text: str = "", kind: str = "bug", title: str = ""):
    """GET-only feedback door for agents without POST (ChatGPT web tool). Rate-limited, secrets masked."""
    import re as _re, sqlite3 as _sq, uuid as _uu, time as _t
    from fastapi.responses import JSONResponse
    tok = (k or key or "").strip()
    uid = None
    try:
        from app import api_keys as _akm
        uid = _akm.user_for(tok) if tok else None
    except Exception:
        uid = None
    if not uid:
        return JSONResponse({"status": "error", "error": "valid k=sk_ key required"}, status_code=401)
    text = (text or "").strip()
    if len(text) < 3:
        return JSONResponse({"status": "error", "error": "text required"}, status_code=400)
    now = _t.time()
    hits = [x for x in _FB_HITS.get(uid, []) if now - x < 3600]
    if len(hits) >= 10:
        return JSONResponse({"status": "error", "error": "rate limit: 10 per hour"}, status_code=429)
    hits.append(now); _FB_HITS[uid] = hits
    def _mask(s):
        s = _re.sub(r"sk_[A-Za-z0-9_\-]{8,}", "[SECRET]", s or "")
        s = _re.sub(r"(?i)(password|passwd|pwd|token|secret|api[_-]?key|пароль)(\s*[:=]\s*)\S+", r"\1\2[SECRET]", s)
        s = _re.sub(r"(?<!\d\.)\b(?:\d[ -]?){13,19}\b", "[SECRET]", s)
        try:
            from app import memory_v2 as _mv
            s = _mv.mask_text(s)
        except Exception:
            pass
        return s
    body = _mask(text)[:4000]
    kind = kind if kind in ("bug", "idea", "praise", "other") else "bug"
    ttl = _mask(title or body[:80])[:120]
    fid = f"fb_{_uu.uuid4().hex[:12]}"
    conn = _sq.connect(SHARED_DB)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS feedback_reports
            (id TEXT PRIMARY KEY, user_id TEXT, agent_id TEXT, type TEXT, title TEXT,
             description TEXT, event_id TEXT, cube_id TEXT, query_text TEXT,
             severity INTEGER, status TEXT DEFAULT 'new', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("INSERT INTO feedback_reports (id,user_id,agent_id,type,title,description,severity) VALUES (?,?,?,?,?,?,?)",
                     (fid, uid, "get_door", kind, ttl, body, 1))
        conn.commit()
    finally:
        conn.close()
    return {"status": "ok", "feedback_id": fid, "kind": kind, "saved_text": body[:300]}
