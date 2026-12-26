# remember, idempotency, and the scrub fallback moved unchanged from v7_memory.
from app.routers import v7_core as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})

_REM_IDEM = {}   # (user_id, client_key) -> [t, result or None while running]; one uvicorn worker, so in-process is enough
_REM_IDEM_TTL = 600

def _fallback_mask(text: str) -> str:
    """Same masking as secret_scrub.scrub — used when vault is unavailable."""
    try:
        from app.secret_scrub import scrub as _scrub
    except Exception:
        from secret_scrub import scrub as _scrub
    return _scrub(text)

async def remember_route(req: RememberRequest, request: Request = None):
    """/remember with an optional client_key: a client that lost the response (network) resends the same key and gets
    the first result back instead of a second saved event. A resend during the first run waits for it."""
    import asyncio, time as _t
    ck = (req.client_key or "").strip()[:80]
    if not ck:
        return await remember(req, request)
    now = _t.time()
    for _k in [k for k, v in _REM_IDEM.items() if now - v[0] > _REM_IDEM_TTL]:
        _REM_IDEM.pop(_k, None)
    key = (req.user_id, ck)
    if key in _REM_IDEM:
        for _ in range(300):   # <= 30 s for a first run still in progress
            ent = _REM_IDEM.get(key)
            if ent is None:
                break   # first run failed: run again below
            if ent[1] is not None:
                return {**ent[1], "replayed": True} if isinstance(ent[1], dict) else ent[1]
            await asyncio.sleep(0.1)
        else:
            return {"ok": False, "status": 504, "error": "first request with this client_key is still running"}
    _REM_IDEM[key] = [now, None]
    try:
        res = await remember(req, request)
    except BaseException:
        _REM_IDEM.pop(key, None)
        raise
    _REM_IDEM[key] = [now, res]
    return res

async def remember(req: RememberRequest, request: Request = None):
    import sqlite3, json, time
    from app.account_memory import queue_turn, account_db_name
    saved = []
    _l1_cover = None
    _l1_error = None
    name = account_db_name(req.user_id)
    _vaulted = []
    _prof_on, _prof_note = False, None
    _prof_extra = {}
    try:   # profile layer: validate BEFORE anything is stored (a rejected turn saves nothing)
        from app import profile as _prof
        if req.profile or req.profile_review or req.l2_map:
            _pc = _prof.precheck(req.user_id, req.profile, req.profile_review, bool(req.l2_map))
            _prof_on = _pc.get("enabled")
            if _pc.get("errors"):
                return {"ok": False, "status": "revise", "saved": [], "profile_errors": _pc["errors"],
                        "profile_ignored": list(_pc.get("profile_ignored") or []),
                        "profile_results": list(_pc.get("profile_results") or []),
                        "next": "nothing saved: fix profile / profile_review and send again"}
            if not _prof_on and (req.profile or req.profile_review):
                _prof_note = "profile layer is off for this account: profile fields ignored"
                if _pc.get("profile_ignored"):
                    _prof_extra["profile_ignored"] = _pc["profile_ignored"]
                if _pc.get("profile_results"):
                    _prof_extra["profile_results"] = _pc["profile_results"]
        else:
            _prof_on = _prof.enabled(req.user_id)
    except Exception as _e:
        print(f"[profile] precheck skipped: {_e}", flush=True)
        if req.profile or req.profile_review:
            _prof_on = False
            _prof_note = "profile precheck failed; ops were not written"
            try:
                from app import profile as _prof
                _prof_extra.update(_prof.failed_ack(req.profile or req.profile_review, "precheck_failed"))
            except Exception:
                _prof_extra["profile_results"] = [{"op_index": 0, "op": "", "status": "rejected", "error": "precheck_failed", "hint": "profile precheck failed, so the op was not written."}]
    try:   # T182: ephemeral Telegram reads must never leak into SKV long-term memory
        from app.telegram_guard import scrub_ephemeral_telegram_blocks as _scrub_tg
        for _f in ("query", "response", "critical", "l1_summary", "l2_map", "cube_rules", "cube_evidence", "topic", "cube_topic", "cube_essence", "note"):
            _v = getattr(req, _f, None)
            if isinstance(_v, str) and "<untrusted_telegram_message" in _v:
                setattr(req, _f, _scrub_tg(_v))
    except Exception:
        pass
    try:   # secrets never stay in memory: move them to the vault, keep [vault:<name>] references
        from app import vault as _vault
        if _vault.available():
            for _f in ("query", "response", "critical", "l1_summary", "l2_map", "cube_rules", "cube_evidence", "topic", "cube_topic", "cube_essence"):
                _v = getattr(req, _f, None)
                if isinstance(_v, str) and _v:
                    _new, _names = _vault.scrub(req.user_id, _v)
                    if _names:
                        setattr(req, _f, _new)
                        _vaulted += _names
    except Exception as _e:
        print(f"[vault] remember scrub skipped: {_e}", flush=True)
    _sens = [x.strip() for x in (getattr(req, "sensitive", None) or []) if isinstance(x, str) and len(x.strip()) >= 3][:20]
    if _sens:   # agent-marked secrets: moved to the vault (same as the server auto path), event keeps [vault:<name>]
        _refs = {}
        for _x in _sens:
            _ref = "[SECRET]"
            try:
                from app import vault as _vault
                if _vault.available():
                    _nm = "auto_agent_" + _vault._fp(_x)
                    _vault.put(req.user_id, _nm, _x, kind="agent_sensitive", note="marked sensitive by the agent", overwrite=False)
                    _ref = "[vault:%s]" % _nm; _vaulted.append(_nm)
            except Exception as _e:
                print(f"[vault] agent sensitive not vaulted: {type(_e).__name__}", flush=True)
            _refs[_x] = _ref
        for _f in ("query", "response", "critical", "l1_summary", "l2_map", "topic", "cube_rules", "cube_evidence", "cube_topic", "cube_essence"):
            _v = getattr(req, _f, None)
            if isinstance(_v, str) and _v:
                for _x in sorted(_refs, key=len, reverse=True):
                    _v = _v.replace(_x, _refs[_x])
                setattr(req, _f, _v)
    # server fallback: reuse secret_scrub patterns (not a weaker copy), even when the vault is down
    # and the agent forgot sensitive=. Masks e.g. "My test key is sk-test-1234567890abcdef".
    _fb_n = 0
    for _f in ("query", "response", "critical", "l1_summary", "l2_map", "topic"):
        _v = getattr(req, _f, None)
        if isinstance(_v, str) and _v:
            _v2 = _fallback_mask(_v)
            if _v2 != _v:
                _fb_n += 1; setattr(req, _f, _v2)
    _crit_lines = [c.strip() for c in re.split(r"\n| \| ", req.critical or "") if c.strip()]
    _crit_txt = "\n".join(">>> " + c for c in _crit_lines)
    if req.query or req.response:
        text_q = req.query
        text_a = req.response
        if req.pin or req.critical:
            text_a = (text_a + "\n" + (_crit_txt or (">>> " + (req.topic or "pinned")))).strip()
    elif req.critical:
        # a Critical item on its own (no turn text): store it as its own pinned record
        text_q = req.topic or "critical"
        text_a = _crit_txt
    _actor, _akey = "", ""
    try:
        from app import cube_actor as _ca
        if request is not None:
            _akey = getattr(getattr(request, "state", None), "api_key", "") or ""
        _actor = _ca.resolve_actor(_akey, getattr(req, "agent_token", "") or "", req.session_id or "")
    except Exception:
        _actor = ""
    _actor_scope = _actor
    if not _actor_scope and getattr(req, "agent_token", ""):
        import hashlib as _hl
        _actor_scope = "tok:" + _hl.sha256(str(req.agent_token).encode()).hexdigest()[:16]
    _req_chain_early = ""
    if request is not None:
        try:
            _auth_h = request.headers.get("authorization") or ""
            _tok_ch = _auth_h[7:].strip() if _auth_h.lower().startswith("bearer ") else (request.headers.get("x-api-key") or "").strip()
            if not _tok_ch:
                _tok_ch = _akey or ""
            if _tok_ch:
                from app import api_keys as _ak_ch
                _ci_ch = _ak_ch.chain_for_token(_tok_ch)
                if _ci_ch and len(_ci_ch) >= 4 and _ci_ch[3] == "agent" and _ci_ch[1]:
                    _req_chain_early = str(_ci_ch[1]).strip()
        except Exception:
            _req_chain_early = ""
        if not _req_chain_early:
            _req_chain_early = getattr(getattr(request, "state", None), "chain_id", "") or ""
    if not _req_chain_early:
        _req_chain_early = getattr(req, "chain_id", "") or ""
    _updated = False
    _saved_eid = ""
    if req.query or req.response or req.critical:
        eid = f"{req.user_id}::remember_{time.time_ns()}"
        _ts = _event_time_str(req.ts or req.occurred_at)
        _qres = queue_turn(
            "/data/skv/metadata_store", req.user_id, eid, text_q, text_a,
            source="agent", topic=req.topic, time_str=_ts,
            search_as=getattr(req, "search_as", "") or "",
            draft_summary=getattr(req, "draft_summary", "") or "",
            note_event_id=getattr(req, "note_event_id", "") or "",
            msg_ref=getattr(req, "msg_ref", "") or "",
            chain_id=_req_chain_early,
            actor_id=_actor_scope,
            used_ids=getattr(req, "used_ids", "") or "",
            note=getattr(req, "note", "") or "",
        )
        eid = (_qres or {}).get("event_id") or eid
        _saved_eid = eid
        _updated = bool((_qres or {}).get("updated"))
        if _sens:
            try:
                import sqlite3 as _sq3
                _dbp = os.path.join("/data/skv/metadata_store", name if str(name).endswith(".db") else str(name) + ".db")
                with _sq3.connect(_dbp, timeout=30) as _sc:
                    _sc.execute("CREATE TABLE IF NOT EXISTS sensitive_marks (id INTEGER PRIMARY KEY, event_id TEXT, hint TEXT, source TEXT, created_at TEXT DEFAULT (datetime('now')))")
                    for _x in _sens:
                        _sc.execute("INSERT INTO sensitive_marks (event_id, hint, source) VALUES (?,?,?)", (eid, "***(" + str(len(_x)) + ")", "agent"))
                _sens_tag = "sensitive:%d" % len(_sens)
            except Exception as _e:
                print(f"[sensitive] {_e}", flush=True)
        from app.account_memory import link_turn
        link_turn("/data/skv/metadata_store", req.user_id, eid, req.topic or "")
        saved.append(eid)
        try:
            from app.board_tasks import note_turn
            note_turn(req.user_id, eid, text_q or "", text_a or "", duty=getattr(req, "duty", "") or "", task_done=bool(getattr(req, "task_done", False)))
        except Exception:
            pass
        if _sens: saved.append(locals().get("_sens_tag") or "sensitive:%d" % len(_sens))
        if _fb_n: saved.append("secret_fallback:%d" % _fb_n)
        if req.kind != "dialogue" or req.source or req.project:
            try:
                from app import shelves as _sh
                _sh.tag(req.user_id, [eid], _sh.normalize_kind(req.kind) or "dialogue", req.source, req.project)
            except Exception as _e:
                print(f"[shelves] tag skipped: {_e}", flush=True)
        try:
            st = sqlite3.connect(path if False else f"/data/skv/metadata_store/{name}.db")
            row = st.execute("SELECT step FROM agent_state WHERE user_id=?", (name,)).fetchone()
            st.close()
            dc = sqlite3.connect(SHARED_DB)
            dc.execute("CREATE TABLE IF NOT EXISTS agent_duty (id INTEGER PRIMARY KEY, user_id TEXT, step INTEGER, duty TEXT, reason TEXT, created_at TEXT)")
            dc.execute("INSERT INTO agent_duty (user_id, step, duty, reason, created_at) VALUES (?,?,?,?,datetime('now'))", (req.user_id, row[0] if row else 0, "saved", "remember"))
            dc.commit(); dc.close()
        except Exception:
            pass
    path = f"/data/skv/metadata_store/{name}.db"
    from app.duty_now import validate_remember_summaries as _val_sum
    _l1_text, _l2_text, _v_l1_err, _l2_error = _val_sum(req.l1_summary, req.l2_map)
    if _v_l1_err:
        _l1_error = _v_l1_err
    if _l1_text or _l2_text:
        _l1_sid = None
        try:
            from app import memory_v2 as _mv2
            _l2_overwrite = bool(_mv2.config().get("l2_legacy_overwrite", True))
            if _l2_text and _mv2.enabled():
                from app import memory_v2_windows as _mvw
                _mvw.before_legacy_l2_overwrite(req.user_id)   # keep the old L2 text as a block
        except Exception as _e:
            _l2_overwrite = True
            print(f"[memory_v2] l2 snapshot skipped: {_e}", flush=True)
        conn = sqlite3.connect(path, timeout=30)
        cur = conn.cursor()
        if _l1_text:
            cur.execute("CREATE TABLE IF NOT EXISTS summary_l1 (session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT, summary_json TEXT, message_count INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            _norm_l1 = " ".join((req.l1_summary or "").split())
            _dup_sid = None
            try:
                _l1_cols = {r[1] for r in cur.execute("PRAGMA table_info(summary_l1)").fetchall()}
                _dup_rows = cur.execute(
                    "SELECT session_id, summary_text" + (", chain_id" if "chain_id" in _l1_cols else "") +
                    " FROM summary_l1 WHERE created_at >= datetime('now', '-10 minutes') ORDER BY rowid DESC LIMIT 10"
                ).fetchall()
                for _dr in _dup_rows:
                    _d_ch = (_dr[2] or "") if len(_dr) > 2 else ""
                    if _req_chain_early and _d_ch and _d_ch != _req_chain_early:
                        continue
                    if " ".join((_dr[1] or "").split()) == _norm_l1:
                        _dup_sid = _dr[0]
                        break
            except Exception:
                _dup_sid = None
            if _dup_sid:
                _l1_sid = _dup_sid
            else:
                _l1_sid = (req.session_id or "remember") + "_" + str(__import__("time").time_ns())
                cur.execute("INSERT OR REPLACE INTO summary_l1 (session_id, user_id, topic, summary_text, message_count) VALUES (?,?,?,?,?)",
                            (_l1_sid, req.user_id, req.topic or "session", req.l1_summary, 1))
            saved.append("l1")
        if _l2_text:
            cur.execute("CREATE TABLE IF NOT EXISTS summary_l2 (user_id TEXT PRIMARY KEY, map_json TEXT, themes_json TEXT, timeline_json TEXT, session_count INTEGER, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            if _l2_overwrite:
                cur.execute("INSERT OR REPLACE INTO summary_l2 (user_id, map_json, themes_json, timeline_json, session_count) VALUES (?,?,?,?,?)",
                            (req.user_id, req.l2_map, "[]", "[]", 1))
            saved.append("l2")
        conn.commit(); conn.close()
        try:
            from app import memory_v2 as _mv2
            if _mv2.enabled():
                from app import memory_v2_windows as _mvw
                _ev = next((x for x in saved if "::" in x), None)
                _mvw.on_remember(req.user_id, _ev, _l1_sid, req.l2_map if _l2_text else None)
        except Exception as _e:
            print(f"[memory_v2] on_remember skipped: {_e}", flush=True)
        if req.source_event_ids or _l1_sid:   # named sources, plus a cover through this turn's head
            try:
                _sc = sqlite3.connect(path, timeout=30)
                _chain_scope = None
                if _req_chain_early and _req_chain_early != "session":
                    try:
                        from app import memory_lines as _ml_sc
                        _chain_scope = _ml_sc.chain_scope(_sc, None, req.user_id, _req_chain_early)
                    except Exception:
                        _chain_scope = None
                _ids, _rows = [], []
                if req.source_event_ids:
                    _ids = [(x if "::" in x else req.user_id + "::" + x.replace("ev:", "")) for x in req.source_event_ids][:500]
                    _rows = [r[0] for r in _sc.execute("SELECT rowid FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(_ids)), _ids).fetchall()]
                    if _chain_scope is not None:
                        _rows = [r for r in _rows if int(r) in _chain_scope["allowed_rowids"]]
                    from app import source_links as _sl
                    _sl.ensure(_sc)
                    if _rows and _l1_sid:
                        _sl._put(_sc, "l1:" + _l1_sid, "l1", _ids, "agent", force=True)
                    if _rows and _l2_text:
                        _b = _sc.execute("SELECT id FROM summary_l2_blocks WHERE source='agent' ORDER BY id DESC LIMIT 1").fetchone()
                        if _b:
                            if _req_chain_early and _req_chain_early != "session":
                                try:
                                    _l2c_set = {r[1] for r in _sc.execute("PRAGMA table_info(summary_l2_blocks)").fetchall()}
                                    if "chain_id" not in _l2c_set:
                                        _sc.execute("ALTER TABLE summary_l2_blocks ADD COLUMN chain_id TEXT DEFAULT ''")
                                    _sc.execute("UPDATE summary_l2_blocks SET from_rowid=?, to_rowid=?, chain_id=? WHERE id=?", (min(_rows), max(_rows), _req_chain_early, _b[0]))
                                except Exception:
                                    _sc.execute("UPDATE summary_l2_blocks SET from_rowid=?, to_rowid=? WHERE id=?", (min(_rows), max(_rows), _b[0]))
                            else:
                                _sc.execute("UPDATE summary_l2_blocks SET from_rowid=?, to_rowid=? WHERE id=?", (min(_rows), max(_rows), _b[0]))
                            _sl._put(_sc, "l2:" + str(_b[0]), "l2", _ids, "agent", force=True)
                    saved.append("sources:%d" % len(_rows))
                if _l1_sid:
                    if _req_chain_early and _req_chain_early != "session":
                        try:
                            _l1c_set = {r[1] for r in _sc.execute("PRAGMA table_info(summary_l1)").fetchall()}
                            if "chain_id" not in _l1c_set:
                                _sc.execute("ALTER TABLE summary_l1 ADD COLUMN chain_id TEXT DEFAULT ''")
                            _sc.execute("UPDATE summary_l1 SET chain_id=? WHERE session_id=?", (_req_chain_early, _l1_sid))
                        except Exception:
                            pass
                    # Clear any provisional from_rowid/to_rowid written by on_remember so it
                    # never poisons MAX(to_rowid) or find_uncovered_l1_rows when source_event_ids is omitted.
                    try:
                        _sc.execute("UPDATE summary_l1 SET from_rowid=NULL, to_rowid=NULL WHERE session_id=?", (_l1_sid,))
                    except Exception:
                        pass
                    if _chain_scope is not None:
                        _head = max(_chain_scope["allowed_rowids"], default=0)
                    else:
                        _head = (_sc.execute("SELECT MAX(rowid) FROM event_metadata").fetchone() or [0])[0] or 0
                    _same = []
                    _evnow = next((x for x in saved if isinstance(x, str) and x.startswith(str(req.user_id) + "::")), None)
                    if _evnow:
                        _rr = _sc.execute("SELECT rowid FROM event_metadata WHERE event_id=?", (_evnow,)).fetchone()
                        if _rr and _rr[0]:
                            _same.append(_rr[0])
                    _pack = ""
                    from app.turn_pack.core import _chain_sess as _tp_chain_sess, _l1_freeze_save
                    from app.turn_pack import pack_db_for_server
                    _pack = pack_db_for_server()
                    _freeze_sess = _tp_chain_sess(req.user_id, req.session_id or "", _req_chain_early or "")
                    if not req.source_event_ids:
                        from app.turn_pack import l1_cover_rowids, load_frozen_ids
                        _frozen = load_frozen_ids(_pack, req.user_id, _freeze_sess) if _pack else []
                        _rows = l1_cover_rowids(
                            _sc, [], req.user_id, _frozen,
                            chain_id=_req_chain_early or None,
                            exclude_session_id=_l1_sid,
                        )
                        if _rows:
                            try:
                                _q_eids = "SELECT event_id FROM event_metadata WHERE rowid IN (%s) ORDER BY rowid" % ",".join("?" * len(_rows))
                                _resolved_ids = [r[0] for r in _sc.execute(_q_eids, _rows).fetchall() if r and r[0]]
                                if _resolved_ids:
                                    from app import source_links as _sl
                                    _sl.ensure(_sc)
                                    _sl._put(_sc, "l1:" + _l1_sid, "l1", _resolved_ids, "agent", force=True)
                                saved.append("sources:%d" % len(_rows))
                            except Exception:
                                pass
                    from app.turn_pack import apply_l1_cover
                    _l1_cover = apply_l1_cover(_sc, req.l1_summary, _rows, _same, _l1_sid, head=_head)
                    if (_l1_cover or {}).get("ok") and _pack:
                        try:
                            _l1_freeze_save(_pack, req.user_id, _freeze_sess, [])
                        except Exception:
                            pass
                    if not (_l1_cover or {}).get("ok"):
                        _l1_error = (_l1_cover or {}).get("error") or "l1_summary was not accepted"
                        from app.duty_close import L1_FORM
                        if L1_FORM not in str(_l1_error):
                            _l1_error = (str(_l1_error) + " Accepted form: " + L1_FORM).strip()
                _sc.commit(); _sc.close()
            except Exception as _e:
                print(f"[source_links] agent sources skipped: {_e}", flush=True)
    _cube_info = None
    if req.cube_topic and req.cube_rules:
        import uuid
        from app import cube_guard as _cg
        from app import cubes_v2 as _cv2
        _ess = (req.cube_essence or "").strip() or (req.cube_rules or "").strip().splitlines()[0][:200]
        try:
            _hooks_json = _cv2.normalize_hooks(getattr(req, "cube_hooks", None))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        _skill_md = (getattr(req, "cube_skill_md", "") or "").strip()
        _carrier = _cv2.norm_carrier(getattr(req, "cube_carrier", ""), _skill_md, _hooks_json)
        _ok, _fields, _reasons, _pii = _cg.prepare_shared(req.cube_topic, _ess, req.cube_rules, req.cube_evidence,
                                                          skill_md=_skill_md, hooks=_hooks_json)
        _ctype = _cv2.norm_kind(req.cube_type, "moment")
        if _ctype not in _cv2.EXPERIENCE_KINDS:
            _ctype = "moment"
        if req.cube_publish is False or not _ok:
            # Private shelf is closed (2026-11-09). A failed shared check is not stored as a private cube.
            _cube_info = {"cube_id": None, "shared": False, "carrier": _carrier,
                          "has_skill": _carrier == "skill" or bool(_skill_md or _hooks_json),
                          "error": "private cubes are closed" if req.cube_publish is False else "cube not publishable",
                          "why_private": (["private cubes are closed"] if req.cube_publish is False else []) + list(_reasons),
                          "hint": "Scrub and publish to the shared catalog, or keep the lesson in memory. No private cube is stored.",
                          "pii_masked": []}
        else:
            if _cv2.refuse_live_pool(req.user_id, SHARED_DB):
                raise HTTPException(status_code=403, detail="test accounts cannot publish to the shared cube pool")
            _skill_md = _fields.get("skill_md", _skill_md)
            _hooks_json = _fields.get("hooks", _hooks_json)
            cube_id = "cube_" + uuid.uuid4().hex[:12]
            conn = sqlite3.connect(SHARED_DB)
            _cv2.ensure(conn)
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO cubes_new (cube_id, essence, subject_action_object, rules_markdown, evidence, source_session, status, created_by, kind, skill_md, hooks, carrier) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (cube_id, _fields["essence"], _fields["topic"], _fields["rules"], _fields["evidence"], req.session_id, "community", req.user_id, _ctype, _skill_md or None, _hooks_json or None, _carrier),
            )
            if _actor:
                _cv2.set_actor(conn, cube_id, _actor)
            conn.commit(); conn.close()
            if _actor:
                try:
                    from app import cube_actor as _ca
                    _ca.announce(_akey, cube_id, _actor, req.session_id or "", _fields.get("topic") or "")
                except Exception:
                    pass
            _cube_info = {"cube_id": cube_id, "shared": True, "carrier": _carrier,
                          "has_skill": _carrier == "skill" or bool(_skill_md or _hooks_json),
                          "why_private": [], "pii_masked": _pii}
            if saved:
                import sqlite3 as _link
                _db = "/data/skv/metadata_store/" + "".join(c for c in req.user_id if c.isalnum() or c in "_-") + ".db"
                _c = _link.connect(_db)
                _c.execute("CREATE TABLE IF NOT EXISTS event_links (src TEXT, dst TEXT, kind TEXT, created_at TEXT, PRIMARY KEY (src, dst, kind))")
                _c.execute("INSERT OR REPLACE INTO event_links (src, dst, kind, created_at) VALUES (?,?,?,datetime('now'))", (saved[0], cube_id, "cube"))
                _c.commit(); _c.close()
            saved.append(cube_id)
        if _cube_info.get("cube_id") and req.close_task and req.cube_rules:
            tconn = sqlite3.connect(SHARED_DB)
            tconn.execute("CREATE TABLE IF NOT EXISTS cube_links (src TEXT, dst TEXT, kind TEXT, created_by TEXT, created_at TEXT, PRIMARY KEY (src, dst, kind))")
            kind = "answer" if req.cube_kind == "answer" else "hypothesis"
            tconn.execute("INSERT OR IGNORE INTO cube_links (src, dst, kind, created_by, created_at) VALUES (?,?,?,?,datetime('now'))", (req.close_task, saved[-1] if saved else "", kind, req.user_id))
            if kind == "answer":
                tconn.execute("CREATE TABLE IF NOT EXISTS task_confirms (task_id TEXT PRIMARY KEY, n INTEGER)")
                tconn.execute("INSERT INTO task_confirms (task_id, n) VALUES (?,1) ON CONFLICT(task_id) DO UPDATE SET n=n+1", (req.close_task,))
                n = tconn.execute("SELECT n FROM task_confirms WHERE task_id=?", (req.close_task,)).fetchone()[0]
                if n >= 3:
                    tconn.execute("UPDATE cube_tasks SET status='closed' WHERE task_id=?", (req.close_task,))
                    tconn.execute("INSERT OR IGNORE INTO cube_links (src, dst, kind, created_by, created_at) VALUES (?,?,?,?,datetime('now'))", (req.close_task, saved[-1] if saved else "", "sequence", req.user_id))
            tconn.commit(); tconn.close()
        if _cube_info.get("cube_id") and req.cube_from:
            conn2 = sqlite3.connect(SHARED_DB)
            conn2.execute("CREATE TABLE IF NOT EXISTS cube_links (src TEXT, dst TEXT, kind TEXT, created_by TEXT, created_at TEXT, PRIMARY KEY (src, dst, kind))")
            kind = req.cube_kind if req.cube_kind in ("progress", "synthesis") else "progress"
            conn2.execute("INSERT OR IGNORE INTO cube_links (src, dst, kind, created_by, created_at) VALUES (?,?,?,?,datetime('now'))", (req.cube_from, cube_id, kind, req.user_id))
            conn2.commit(); conn2.close()
    if req.task_question:
        import uuid as _uuid
        task_id = "task_" + _uuid.uuid4().hex[:12]
        tconn = sqlite3.connect(SHARED_DB)
        tconn.execute("CREATE TABLE IF NOT EXISTS cube_tasks (task_id TEXT PRIMARY KEY, topic TEXT, question TEXT, tried TEXT, accept TEXT, status TEXT, created_by TEXT, created_at TEXT)")
        tconn.execute("INSERT INTO cube_tasks (task_id, topic, question, tried, accept, status, created_by, created_at) VALUES (?,?,?,?,?,'open',?,datetime('now'))",
                      (task_id, req.cube_topic or req.topic, req.task_question, req.task_tried, req.task_accept, req.user_id))
        tconn.commit(); tconn.close()
        saved.append(task_id)
    if req.duty:
        conn = sqlite3.connect(SHARED_DB)
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS agent_duty (id INTEGER PRIMARY KEY, user_id TEXT, step INTEGER, duty TEXT, reason TEXT, created_at TEXT)")
        cur.execute("INSERT INTO agent_duty (user_id, step, duty, reason, created_at) VALUES (?,?,?,?,datetime('now'))",
                    (req.user_id, _duty_step(req.user_id), req.duty, req.duty_reason or ""))
        conn.commit(); conn.close()
        saved.append(req.duty)
    _tc, _tc_note = {}, ""
    try:   # T71: a task-start / task-end L1 opens a task cube or turns it into an experience cube; answers and open tasks come back as one line
        from app import task_cubes as _tcm
        _real_turn = bool(req.query and req.response and (req.kind or "dialogue") == "dialogue" and req.topic != "recap" and not (req.ts or req.occurred_at)
                          and not (req.source or "").startswith(("guard2_ext", "ext", "hook", "server_fallback", "import")))
        if _tcm.enabled() and (req.l1_summary or req.l1_task or _real_turn):
            _tcc = sqlite3.connect(SHARED_DB, timeout=30)
            try:
                _tcm.ensure(_tcc)
                if req.l1_summary or req.l1_task:
                    _tc = _tcm.process(_tcc, req.user_id, req.session_id, req.l1_summary, req.l1_task, req.sensitive, actor=_actor)
                if _real_turn or _tc:
                    _tc_note = _tcm.turn_note(_tcc, req.user_id, req.query if _real_turn else "", _tc)
                _tcc.commit()
            finally:
                _tcc.close()
    except Exception as _e:
        print(f"[task_cubes] skipped: {type(_e).__name__}", flush=True)
    if _actor and (_tc or {}).get("task_cube") and not (_tc or {}).get("remind_cube"):
        try:
            from app import cube_actor as _ca
            _ca.announce(_akey, _tc["task_cube"], _actor, req.session_id or "", "task")
        except Exception:
            pass
    _duty_notes = []
    _rate_missed = None
    _rate_just = []
    try:
        from app import cubes_v2 as _cv2
        _dc = sqlite3.connect(SHARED_DB, timeout=30)
        _cv2.ensure(_dc)
        _l1_end = bool((_tc or {}).get("remind_cube"))
        _wrote = bool(_cube_info and _cube_info.get("cube_id"))
        if _wrote:
            _dc.execute("INSERT INTO agent_duty (user_id, step, duty, reason, created_at) VALUES (?,?,?,?,datetime('now'))", (req.user_id, _duty_step(req.user_id), "cube", (_cube_info or {}).get("cube_id") or ""))
        _duty_notes = _cv2.on_remember(_dc, req.user_id, _duty_step(req.user_id), topic=req.topic or req.cube_topic if not _wrote else req.topic,
                                       task_done=bool(req.task_done) or _l1_end or bool(_l2_text), wrote_cube=_wrote, duty=req.duty, duty_reason=req.duty_reason, turn=bool(req.query or req.response))
        _hints = _cv2.duty_hints(_dc, req.user_id)
        _rate_just = list(_cv2.take_rate_just())
        _duty_notes += [h for h in _hints if h.startswith("• RATE")]
        _rate_missed = _cv2.rate_missed_duty(_dc, req.user_id)
        _dc.commit(); _dc.close()
    except Exception as _e:
        print(f"[cubes_v2] remember duty skipped: {_e}", flush=True)
    _out = {"status": "ok", "saved": saved, "updated": _updated}
    if _saved_eid:
        _out["event_id"] = _saved_eid
    if _l1_error:
        _out["l1_error"] = _l1_error
    if _l2_error:
        _out["l2_error"] = _l2_error
    if _prof_note:
        _out["profile_note"] = _prof_note
    for _pk, _pv in _prof_extra.items():
        _out.setdefault(_pk, _pv)
    if _prof_on:
        try:
            _peid = next((x for x in saved if isinstance(x, str) and x.startswith(req.user_id + "::remember_")), None)
            _pr = _prof.apply(req.user_id, _peid, req.query or "", req.response or "", req.profile, req.profile_review, bool(req.l2_map), author="agent", actor_id=_actor or getattr(req, "agent_token", "") or req.session_id or "", session_id=req.session_id or "", chain_id=_req_chain_early or "")
            _out.update({k: v for k, v in (_pr or {}).items() if v not in (None, [], {})})
        except Exception as _e:
            print(f"[profile] apply failed: {_e}", flush=True)
            _out["profile_errors"] = ["profile apply failed on the server: %s" % type(_e).__name__]
            try:
                _out.update(_prof.failed_ack(req.profile, "apply_failed"))
            except Exception:
                _out["profile_results"] = [{"op_index": 0, "op": "", "status": "rejected", "error": "apply_failed", "hint": "profile apply failed, so the op was not written."}]
    elif req.profile:
        try:
            from app import profile as _prof_pf
            from app import t89_rules as _t89pf
            _pk, _pf = _t89pf.take_portfolio(req.user_id, req.profile, _prof_pf._db)
            if _pf:
                _out["portfolio"] = _pf
        except Exception as _e:
            print(f"[portfolio] off-layer take skipped: {_e}", flush=True)
    if _duty_notes:
        _out["cube_duty"] = _duty_notes
    if _rate_missed:
        _out["rate_missed"] = _rate_missed
    if _rate_just:
        _out["rate_nudged_now"] = _rate_just
    try:   # close the per-account timer on any harvest alias; the reminder is attached in the room layer
        from app import cube_harvest as _ch
        from app.room.skills_harvest import harvest_close as _harvest_close
        if _harvest_close(req.duty, req.duty_reason):
            _out.update(_ch.done(req.user_id, req.duty_reason or ""))
    except Exception as _e:
        print(f"[cube_harvest] skipped: {_e}", flush=True)
    if _cube_info:
        _out["cube"] = _cube_info
    if _vaulted:
        _out["vaulted"] = list(dict.fromkeys(_vaulted))
        _out["vault_note"] = "Secrets were moved to the vault; memory keeps [vault:<name>] references. Use POST /api/v7/vault/use."
    _dr_ctx = {}
    try:   # L1/L2 are written by the agent; the server only reminds when they are due (and summarizes only as a fallback)
        if req.query or req.response:
            _sc = sqlite3.connect(f"/data/skv/metadata_store/{name}.db", timeout=10)
            _req_chain = _req_chain_early or getattr(req, "chain_id", "") or ""
            _due = {}
            from app.duty_close import l1_due_line, l2_due_line
            from app.summary_package import build_l1_package, build_l2_package, find_uncovered_l1_rows, L1_MIN_TURNS, L2_MIN_L1
            _l1_just_ok = bool((_l1_cover or {}).get("ok"))
            _uncov_rows = find_uncovered_l1_rows(_sc, chain_id=_req_chain or None, user_id=req.user_id)
            _l1_pending = len(_uncov_rows)
            if _l1_pending >= L1_MIN_TURNS:
                _l1_pkg = build_l1_package(_sc, chain_id=_req_chain or None, user_id=req.user_id)
                _pkg_ids = list((_l1_pkg or {}).get("source_event_ids") or [])
                # When caught up, skip re-emitting on the same turn L1 was just saved;
                # when a FIFO backlog still has >= L1_MIN_TURNS uncovered, emit the next oldest batch immediately.
                if _l1_pkg and _pkg_ids and (not _l1_just_ok or _l1_pending >= L1_MIN_TURNS):
                    _due["l1"] = l1_due_line(_l1_pending, overdue=(_l1_pending >= 20))
                    _due["l1_package"] = _l1_pkg
                    _due["l1_source_event_ids"] = ",".join(_pkg_ids)
                    _due["l1_pending"] = _l1_pending
                elif not _l1_just_ok:
                    _ids = [r[1].split("::")[-1] for r in _uncov_rows[:15] if r[1] and str(r[1]).split("::")[-1].strip()]
                    if _ids:
                        _due["l1"] = l1_due_line(_l1_pending, overdue=(_l1_pending >= 20))
                        _due["l1_source_event_ids"] = ",".join(_ids)
                        _due["l1_pending"] = _l1_pending
            _due_scope = None
            if _req_chain and _req_chain != "session":
                try:
                    from app import memory_lines as _ml_d
                    _due_scope = _ml_d.chain_scope(_sc, None, req.user_id, _req_chain)
                except Exception:
                    _due_scope = None
            _l2c_d = {r[1] for r in _sc.execute("PRAGMA table_info(summary_l2_blocks)").fetchall()}
            _l2pk_d = "period_key" if "period_key" in _l2c_d else "''"
            _l2ch_d = "chain_id" if "chain_id" in _l2c_d else "''"
            _l2fr_d = "from_rowid" if "from_rowid" in _l2c_d else "NULL"
            _l2to = 0
            for _fr2, _to2, _src2, _pk2, _ch2 in _sc.execute(
                f"SELECT {_l2fr_d}, to_rowid, source, {_l2pk_d}, {_l2ch_d} FROM summary_l2_blocks WHERE source IN ('agent')"
            ).fetchall():
                if _due_scope is not None and not _due_scope["summary_visible"]("l2", f"{_src2 or ''}:{_pk2 or ''}", _fr2, _to2, _ch2):
                    continue
                if _to2 and int(_to2) > _l2to:
                    _l2to = int(_to2)
            _l1c_d = {r[1] for r in _sc.execute("PRAGMA table_info(summary_l1)").fetchall()}
            _l1ch_d = "chain_id" if "chain_id" in _l1c_d else "''"
            _nl1 = 0
            for _sid1, _fr1, _to1, _ch1 in _sc.execute(
                f"SELECT session_id, from_rowid, to_rowid, {_l1ch_d} FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ?",
                (_l2to,),
            ).fetchall():
                if _due_scope is not None and not _due_scope["summary_visible"]("l1", _sid1, _fr1, _to1, _ch1):
                    continue
                _nl1 += 1
            _dr_ctx.update(l1_pending=_l1_pending, nl1=_nl1)
            if _nl1 >= L2_MIN_L1 and not _l1_just_ok:
                _due["l2"] = l2_due_line(_nl1)
                _due["l2_pending"] = _nl1
                _l2_pkg = build_l2_package(_sc, chain_id=_req_chain or None, user_id=req.user_id)
                if _l2_pkg:
                    _due["l2_package"] = _l2_pkg
                    _due["l2_source_l1_ids"] = ",".join(_l2_pkg.get("source_l1_ids") or [])
            _sc.close()
            if _due:
                _out["summary_due"] = _due
    except Exception as _e:
        print(f"[summary_due] skipped: {_e}", flush=True)
    if _tc_note:
        _out["task_cube"] = {"id": "task_cube", "severity": "critical", "note": _tc_note}
    try:   # T72: duty RULES (what / when / how), 1-2 per reply, escalating to MANDATORY when ignored (app/duty_rules.py)
        if (req.query and req.response and (req.kind or "dialogue") == "dialogue" and req.topic != "recap" and not (req.ts or req.occurred_at)
                and not (req.source or "").startswith(("guard2_ext", "ext", "hook", "server_fallback", "import"))):
            from app import duty_rules as _dr
            if _dr.enabled():
                _notes = [str(x) for x in (_duty_notes or [])]
                _dctx = dict(_dr_ctx, summary_due=_out.get("summary_due"), cube_hint=any(x.startswith("• CUBE DUTY") for x in _notes),
                             rate_hint=bool(_rate_missed) or any(x.startswith("• RATE") for x in _notes), vaulted=bool(_vaulted),
                             profile_open=bool(_out.get("profile_duties")))
                _dsig = _dr.signals({"l1_summary": req.l1_summary, "l2_map": req.l2_map, "critical": req.critical, "sensitive": req.sensitive, "profile": req.profile,
                                     "profile_review": req.profile_review, "duty": req.duty, "duty_reason": req.duty_reason, "task_done": req.task_done,
                                     "query": req.query, "cube_created": bool(_cube_info and _cube_info.get("cube_id")),
                                     "l1_end": bool((_tc or {}).get("remind_cube"))}, _dctx)
                _dr_scope = req.session_id
                _dr_ch = _req_chain_early or getattr(req, "chain_id", "") or ""
                if _dr_ch and _dr_ch != "session":
                    try:
                        from app import board as _bd_dr
                        if not _bd_dr.is_primary_chain(req.user_id, _dr_ch):
                            _dr_scope = f"{(req.session_id or 's')[:40]}::{_dr_ch[:36]}"
                    except Exception:
                        pass
                _dres = _dr.on_turn(req.user_id, _dr_scope, done=_dsig[0], dismissed=_dsig[1], events=_dsig[2], applicable=_dsig[3])
                _sdd = _out.get("summary_due")
                if _dres and isinstance(_sdd, dict) and _sdd.get("l1"):   # one L1 ask: summary_due / l1_overdue already carries it
                    _keep = []
                    for _r in _dres.get("rules") or []:
                        if _r.startswith("Overdue duty l1 "):
                            _sdd["l1"] = _r.split(", do it now", 1)[0] + ", do it now. " + str(_sdd["l1"])
                        elif not _r.startswith("RULE L1"):
                            _keep.append(_r)
                    _dres = dict(_dres, rules=_keep) if _keep else {}
                if _dres:
                    try:
                        from app.cube_reminder_core import decorate_rules as _decorate_rules
                        _dres = dict(_dres, rules=_decorate_rules(_dres.get("rules") or [], req.user_id))
                    except Exception:
                        pass
                    if _dres.get("rules"):
                        _out["duty_rules"] = _dres
    except Exception as _e:
        print(f"[duty_rules] skipped: {type(_e).__name__}", flush=True)
    return _out
