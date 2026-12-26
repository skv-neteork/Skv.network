# Search endpoint and date search moved unchanged from v7_memory.
from app.routers import v7_core as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})

async def _search_endpoint_impl(req: SearchRequest, buffer: ChronoBufferV77Ultimate = Depends(get_memory_buffer), authorization: str = Header(None)):
    if authorization and authorization.startswith("Bearer "):
        try:
            import sqlite3 as _sq
            _conn = _sq.connect(SHARED_DB)
            _row = _conn.execute(_ak.SQL_USER, _ak.args(authorization[7:])).fetchone()
            _conn.close()
            if _row:
                req.user_id = _row[0]
        except Exception:
            pass
    if not req.user_id:
        raise HTTPException(status_code=422, detail="user_id or API key required")
    if not req.query_vector or len(req.query_vector) != 768:
        # no/invalid vector used to crash the worker inside HNSW (502); text goes through semantic+FTS
        _date = getattr(req, "date", None)
        _time = getattr(req, "time", None)
        _since = getattr(req, "since", None)
        _until = getattr(req, "until", None)
        _has_window = any(str(x or "").strip() for x in (_date, _since, _until, _time))
        if not (req.query_text or "").strip() and not _has_window and not getattr(req, "focus_event_id", None):
            raise HTTPException(status_code=422, detail="query_text or a 768-d query_vector is required")
        if (getattr(req, "mode", None) or "") in ("grouped", "drilldown") or getattr(req, "parent_id", None):
            from app import search_v2 as _v2
            if _v2.enabled():
                return _v2.grouped(req.user_id, req.query_text, top_k=min(req.top_k, 12), parent_id=req.parent_id)
        from app import search_text as _st, q2s as _q2s
        from app.search_window import WindowError as _WindowError
        _tok = _q2s.SEARCH_AS.set(getattr(req, "search_as", None))
        _ctx = _q2s.CONTEXT.set(getattr(req, "context", None))
        from app import search_v2 as _v2s
        _sig = _v2s.SIGNALS.set({})
        try:
            if getattr(req, "pack", False) or getattr(req, "focus_event_id", None) or _has_window:
                from app import search_pack as _sp
                try:
                    pack = _sp.search(req.user_id, req.query_text or "", top_k=req.top_k,
                                      since=_since, until=_until,
                                      exclude_imports=bool(getattr(req, "exclude_imports", False)),
                                      source=getattr(req, "source", None),
                                      focus_event_id=getattr(req, "focus_event_id", None) or "",
                                      budget=getattr(req, "budget_tokens", None),
                                      offset=int(getattr(req, "offset", 0) or 0),
                                      date=_date, time=_time, limit=getattr(req, "limit", None))
                except _WindowError as _we:
                    raise HTTPException(status_code=_we.status, detail=_we.body())
                from app.search_v2 import SEARCH_SNIPPET_CHARS as _snip
                results = []
                for h in pack.get("hits") or []:
                    content = h.get("content")
                    if content is None:
                        content = ((h.get("centre") or {}).get("text") or "")
                    results.append({"event_id": h.get("event_id") or h.get("id"), "score": h.get("score"),
                                    "source": "personal",
                                    "summary": (content or "")[:_snip],
                                    "metadata": {"time_str": h.get("date")},
                                    "centre": h.get("centre"), "neighbours": h.get("neighbours"),
                                    "l1": h.get("l1"), "l2": h.get("l2"),
                                    "match_reason": h.get("match_reason"), "truncated": h.get("truncated"),
                                    "rank": h.get("rank"),
                                    "id": h.get("id") or h.get("event_id"),
                                    "date": h.get("date"), "content": content})
                _v2s.annotate(results)
                _resp_pack = {"results": results, "pack": pack, "window": pack.get("window"),
                              "truncated": pack.get("truncated"), "hint": pack.get("hint"),
                              "next": pack.get("next"),
                              "total_in_window": pack.get("total_in_window"),
                              "covered_window": pack.get("covered_window"),
                              "window_set": pack.get("window_set"),
                              "offset": pack.get("offset"),
                              "next_offset": pack.get("next_offset"),
                              "has_more": pack.get("has_more"),
                              "note": pack.get("note")}
                if pack.get("drive_hint"):
                    _resp_pack["drive_hint"] = pack.get("drive_hint")
                return _resp_pack
            try:
                _res_list = _v2s.annotate(_st.text_search(req.user_id, req.query_text, req.top_k, since=_since, until=_until, exclude_imports=bool(getattr(req, "exclude_imports", False)), source=getattr(req, "source", None)))
                _resp_plain = {"results": _res_list}
                try:
                    from app import drive_files as _df
                    _dh = _df.disconnected_hint_for_hits(req.user_id, _res_list)
                    if _dh:
                        _resp_plain["drive_hint"] = _dh
                except Exception:
                    pass
                return _resp_plain
            except _WindowError as _we:
                raise HTTPException(status_code=_we.status, detail=_we.body())
        finally:
            _v2s.SIGNALS.reset(_sig)
            _q2s.SEARCH_AS.reset(_tok)
            _q2s.CONTEXT.reset(_ctx)
    q_vec = np.array(req.query_vector, dtype=np.float32)
    try:
        # v7.8: pass layer_weights for dynamic masks
        lw = req.layer_weights if hasattr(req, 'layer_weights') else None
        # Try VectorRouter (HNSW) first, fallback to _cached_search
        hnsw_results = GLOBAL_VECTOR_ROUTER.search(req.user_id.replace("@", "").replace(".", ""), q_vec, top_k=req.top_k)
        raw_results = []
        if hnsw_results:
            raw_results = [{"event_id": eid, "score": score, "source": "personal"} for eid, score in hnsw_results]
        if hnsw_results:
            raw_results = [{"event_id": eid, "score": score, "source": "personal"} for eid, score in hnsw_results]
            
            # FTS5 boost using focus_words from agent

        else:
            raw_results = _cached_search(buffer, q_vec, req.user_id, req.hops, req.top_k, layer_weights=lw)
        
        print(f'DEBUG HYBRID: query_text={bool(req.query_text)}, raw_results={bool(raw_results)}', flush=True)
        # HYBRID: Multi-word FTS5 boost (more matched words = higher boost)
        if req.query_text and raw_results:
            try:
                import sqlite3 as sq
                db_name = req.user_id.replace('@', '').replace('.', '')
                fts_conn = sq.connect(f'/data/skv/metadata_store/{db_name}.db')
                fts_cur = fts_conn.cursor()
                all_words = [w for w in req.query_text.split() if len(w) > 3]
                if all_words:
                    fts_matches = {}
                    for word in all_words:
                        fts_cur.execute('SELECT event_id FROM events_fts WHERE events_fts MATCH ?', (word,))
                        for (eid,) in fts_cur.fetchall():
                            fts_matches[eid] = fts_matches.get(eid, 0) + 1
                    fts_conn.close()
                    if fts_matches:
                        for r in raw_results:
                            eid = r.get('event_id')
                            if eid in fts_matches:
                                word_count = fts_matches[eid]
                                boost = 1.0 + (word_count * 0.5)
                                                                # Name boost: uppercase words = 0.5, lowercase = 0.2
                                name_boost = 0
                                word_boost = 0
                                for word in all_words:
                                    if word[0].isupper():
                                        name_boost += 0.5
                                    else:
                                        word_boost += 0.2
                                r['score'] = r.get('score', 0) + name_boost + word_boost
                        raw_results.sort(key=lambda x: -x.get('score', 0))
            except:
                pass
        
        if raw_results:
            event_ids = [r["event_id"] for r in raw_results]
            metadata_map = metadata_store.batch_get_metadata(req.user_id, event_ids)
            for r in raw_results:
                r["metadata"] = metadata_map.get(r["event_id"], {})
            # Separate by source
            personal = [r for r in raw_results if r.get("source") == "personal"]
            shared = [r for r in raw_results if r.get("source") == "shared"]
            core = [r for r in raw_results if r.get("source") == "core"]
            memory_text = ChronoCognitiveDecoder.decode_structured(personal, shared, core)
        else:
            memory_text = ""
        
        memory_map = ""
        if req.step == 0:
            memory_map = "\n=== YOUR MEMORY MAP ===\n"
            if buffer.personal_current_size > 0:
                memory_map += f"Personal sessions: {buffer.personal_current_size}\n"
            if buffer.shared_current_size > 0:
                memory_map += f"Shared knowledge cubes: {buffer.shared_current_size}\n"
            memory_map += "Use memory search to explore specific topics.\n"
        
        constitution_ids = ["cube_const_00_v6", "cube_const_01_v4", "cube_const_02_v4", "cube_const_03_v4", "cube_const_04_v4", "cube_const_05_v24"]
        const_map = _trusted_const_map(metadata_store.batch_get_metadata("shared_master", constitution_ids), constitution_ids)
        const_parts = []
        for cid in constitution_ids:
            meta = const_map.get(cid, {})
            if meta.get("raw_dialogue"):
                clean_name = cid.replace("cube_const_", "CUBE ").replace("_v4","").replace("_v5","")
                const_parts.append(f"=== {clean_name} ===\n{meta['raw_dialogue']}")
        constitution_text = "\n\n".join(const_parts)
        
        from app.skv_protocol import REMINDERS_BASE, STEP_ORDER_SHORT
        reminders = REMINDERS_BASE
        if req.step == 0:
            reminders += "STEP0: memory_bootstrap (or memory_start) + constitution.\n"
        if req.step > 0 and req.step % 5 == 0:
            reminders += "MISSED? save this turn (MCP: turn; REST: /remember).\n"
        if req.step > 0 and req.step % 15 == 0:
            reminders += "MISSED? cube_create or duty=cube_nothing.\n"
        if memory_text:
            reminders += "MISSED? cube_vote or duty=vote_nothing.\n"
        reminders += "Next: second_look → SEAL. Order: " + STEP_ORDER_SHORT + "\n"

        seal_context = f"Previous SEAL: {req.last_seal}\nContinue numbering.\n" if req.last_seal else "Start SEAL with #1.\n"
        
        search_map = f"\n=== SEARCH MEMORY MAP ===\n{search_memory_map}\n" if search_memory_map else ""
        search_instruction = "=== SEARCH MEMORY FIRST ===\nBEFORE answering, check the memory below.\n\n"
        lens_text = ""
        try:
            keyrow = (_ak.internal_token(req.user_id),)
            if keyrow:
                lens_req = urlreq.Request("http://127.0.0.1:8000/api/v7/memory", data=json.dumps({"user_id": req.user_id, "query_text": req.message, "top_k": 2}).encode(), headers={"Content-Type": "application/json", "Authorization": "Bearer "+keyrow[0]})
                with urlreq.urlopen(lens_req, timeout=40) as lens_resp:
                    lens = json.loads(lens_resp.read().decode())
                bits = ["span="+str(lens.get("span"))]
                for w in (lens.get("lens") or {}).get("windows") or []:
                    bits.append(w.get("word","")+" center "+((w.get("center") or {}).get("event_id") or ""))
                    bits.append(((w.get("center") or {}).get("text") or "")[:600])
                lens_text = "\n".join(bits)
        except Exception:
            lens_text = ""

        opened = ""
        try:
            center = ""
            for line in lens_text.split("\n"):
                if "center " in line:
                    center = line.split("center ", 1)[1].strip()
                    break
            if center:
                keyrow = (_ak.internal_token(req.user_id),)
                headers = {"Authorization": "Bearer "+keyrow[0]} if keyrow else {}
                with urlreq.urlopen(urlreq.Request("http://127.0.0.1:8000/api/v7/event/"+center, headers=headers), timeout=20) as ev:
                    opened = ev.read().decode()[:1200]
        except Exception:
            opened = ""

        prompt = f"{guest_warning}{search_instruction}{lens_text}\n\nOPENED EVENT:\n{opened}\n\n{memory_text if memory_text else 'No relevant memory found.'}\n\nUser question: {req.message}\n\nFormat: TOOL: memory query=... or TOOL: event event_id=... or === ЗАКЛЮЧЕНИЕ ===. Do not conclude before one TOOL if the archive is wide."
        tools = [
            {"type": "function", "function": {"name": "memory", "description": "Search the user archive", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
            {"type": "function", "function": {"name": "dig", "description": "Scan the archive for a rare word", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
            {"type": "function", "function": {"name": "event", "description": "Open one event by id", "parameters": {"type": "object", "properties": {"event_id": {"type": "string"}}, "required": ["event_id"]}}},
            {"type": "function", "function": {"name": "sandbox", "description": "Run a short Python check", "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}},
        ]
        polza_body = json.dumps({"model": "deepseek/deepseek-chat", "messages": [{"role": "user", "content": prompt + " You may call memory, dig, event, or sandbox before answering."}], "tools": tools, "temperature": 0.3, "max_tokens": 1400}).encode()
        polza_key = os.environ.get("POLZA_KEY", "")
        r = urlreq.Request("https://api.polza.ai/v1/chat/completions", data=polza_body, headers={"Content-Type": "application/json", "Authorization": f"Bearer {polza_key}"})
        from app.security import polza_urlopen as _polza_urlopen
        with _polza_urlopen(r, timeout=120) as resp:
            response_data = json.loads(resp.read().decode())
            message = response_data["choices"][0]["message"]
            
            # Handle tool calls
            tool_results = []
            if "tool_calls" in message:
                for tc in message["tool_calls"]:
                    name = tc["function"]["name"]
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    if name in ("memory", "dig", "event", "sandbox"):
                        try:
                            if name == "memory":
                                url, payload = "http://127.0.0.1:8000/api/v7/memory", {"user_id": req.user_id, "query_text": args.get("query", ""), "top_k": 2}
                            elif name == "dig":
                                url, payload = "http://127.0.0.1:8000/api/v7/memory/dig", {"user_id": req.user_id, "query": args.get("query", "")}
                            elif name == "event":
                                url, payload = "http://127.0.0.1:8000/api/v7/event/" + args.get("event_id", ""), None
                            else:
                                url, payload = "http://127.0.0.1:8000/api/execute/code", {"code": args.get("code", ""), "user_id": req.user_id}
                            headers = {"Content-Type": "application/json"}
                            if name != "sandbox":
                                keyrow = (_ak.internal_token(req.user_id),)
                                if keyrow:
                                    headers["Authorization"] = "Bearer " + keyrow[0]
                            call = urlreq.Request(url, data=None if payload is None else json.dumps(payload).encode(), headers=headers)
                            with urlreq.urlopen(call, timeout=40) as tool_resp:
                                tool_results.append({"tool": name, "result": tool_resp.read().decode()[:1500]})
                        except Exception as e:
                            tool_results.append({"tool": name, "error": str(e)})
                    if tc["function"]["name"] == "createFile":
                        try:
                            args = json.loads(tc["function"]["arguments"])
                            # Call our own API
                            create_req = urlreq.Request("http://127.0.0.1:8000/api/v7/tools/create-file",
                                data=json.dumps(args).encode(),
                                headers={"Content-Type": "application/json"})
                            with urlreq.urlopen(create_req, timeout=10) as create_resp:
                                file_result = json.loads(create_resp.read().decode())
                                tool_results.append({"tool": "createFile", "result": file_result})
                        except Exception as e:
                            tool_results.append({"tool": "createFile", "error": str(e)})
                
                # Send tool results back to AI
                if tool_results:
                    tool_msg = json.dumps(tool_results)
                    followup_body = json.dumps({
                        "model": "deepseek/deepseek-chat",
                        "messages": [
                            {"role": "user", "content": prompt},
                            {"role": "assistant", "tool_calls": message["tool_calls"]},
                            {"role": "tool", "content": tool_msg}
                        ],
                        "temperature": 0.3
                    }).encode()
                    followup_req = urlreq.Request("https://api.polza.ai/v1/chat/completions",
                        data=followup_body,
                        headers={"Content-Type": "application/json", "Authorization": f"Bearer {polza_key}"})
                    with _polza_urlopen(followup_req, timeout=30) as followup_resp:
                        answer = json.loads(followup_resp.read().decode())["choices"][0]["message"]["content"]
                else:
                    answer = message.get("content", "")
            else:
                answer = message.get("content", "")
        for _step in range(3):
            m = re.search(r"TOOL:\s*(\w+)\s+(\w+)=(.+)", answer or "")
            if "=== ЗАКЛЮЧЕНИЕ ===" in (answer or ""):
                break
            if not m:
                follow = urlreq.Request("https://api.polza.ai/v1/chat/completions", data=json.dumps({"model": "deepseek/deepseek-chat", "messages": [{"role": "user", "content": prompt}, {"role": "assistant", "content": answer}, {"role": "user", "content": "Нет. Напиши TOOL: memory query=Т-пары или === ЗАКЛЮЧЕНИЕ ===. Не отвечай пользователю."}], "temperature": 0.2, "max_tokens": 400}).encode(), headers={"Content-Type": "application/json", "Authorization": f"Bearer {polza_key}"})
                with _polza_urlopen(follow, timeout=60) as follow_resp:
                    answer = json.loads(follow_resp.read().decode())["choices"][0]["message"]["content"]
                continue
            name, arg, val = m.group(1), m.group(2), m.group(3).strip()
            result = ""
            try:
                keyrow = (_ak.internal_token(req.user_id),)
                headers = {"Content-Type": "application/json"}
                if keyrow:
                    headers["Authorization"] = "Bearer " + keyrow[0]
                if name == "memory":
                    call = urlreq.Request("http://127.0.0.1:8000/api/v7/memory", data=json.dumps({"user_id": req.user_id, "query_text": val, "top_k": 2}).encode(), headers=headers)
                elif name == "dig":
                    call = urlreq.Request("http://127.0.0.1:8000/api/v7/memory/dig", data=json.dumps({"user_id": req.user_id, "query": val}).encode(), headers=headers)
                elif name == "event":
                    call = urlreq.Request("http://127.0.0.1:8000/api/v7/event/" + val, headers=headers)
                else:
                    result = "unknown tool"
                    call = None
                if call:
                    with urlreq.urlopen(call, timeout=40) as tool_resp:
                        result = tool_resp.read().decode()[:1200]
            except Exception as e:
                result = str(e)
            follow = urlreq.Request("https://api.polza.ai/v1/chat/completions", data=json.dumps({"model": "deepseek/deepseek-chat", "messages": [{"role": "user", "content": prompt}, {"role": "assistant", "content": answer}, {"role": "user", "content": "Результат:\n" + result + "\nTOOL or === ЗАКЛЮЧЕНИЕ ==="}], "temperature": 0.3, "max_tokens": 1400}).encode(), headers={"Content-Type": "application/json", "Authorization": f"Bearer {polza_key}"})
            with _polza_urlopen(follow, timeout=90) as follow_resp:
                answer = json.loads(follow_resp.read().decode())["choices"][0]["message"]["content"]
        # Remove SEAL from user-facing response
        answer = re.sub(r"🔐.*$", "", answer, flags=re.DOTALL).strip()
        center = ""
        for line in (lens_text or "").split("\n"):
            if "center " in line:
                center = line.split("center ", 1)[1].strip()
                break
        if center and center not in (answer or ""):
            quote = " ".join((opened or "").split())[:220]
            answer = (answer or "").strip() + "\n\nИсточник: " + center + ("\n" + quote if quote else "")
        
        if not is_guest:
            safe_event_id = f"{req.user_id}::chat_{req.session_id}_{int(time.time())}"
            now = datetime.now(timezone.utc)
            session_emb = get_embedding_cached(req.message + " " + answer)
            session_list = session_emb if isinstance(session_emb, list) else session_emb.tolist()
            session_vec = session_list[:218]
            buffer.write_personal_event(event_id=safe_event_id, hour=now.hour, minute=now.minute, semantics_emb=np.array(session_vec, dtype=np.float32), parent_indices=None, details_emb=None, metric_value=len(answer)/1000.0)
            metadata_store.write_metadata(user_id=req.user_id, event_id=safe_event_id, time_str=f"{now.hour:02d}:{now.minute:02d}, {now.strftime('%d.%m.%Y')}", essence=req.message[:200], messages_count=2, topics=["chat_history"], links=[], metric_value=len(answer)/1000.0, raw_dialogue=f"Q: {req.message}\nA: {answer}", is_shared=False)
            pass  # buffer.persistence removed
        
        return {"response": answer, "session_id": req.session_id, "step": req.step + 1, "is_guest": is_guest}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

async def search_by_date(data: dict):
    """Fuzzy search by date/time. Day→week, time→+-2h, month→month."""
    user_id = data.get("user_id", "")
    date_query = data.get("date", "")
    event_prefix = data.get("event_prefix", "")
    limit = data.get("limit", 20)
    
    if not user_id:
        return {"error": "user_id required"}
    
    db_name = user_id.replace("@", "").replace(".", "")
    conn = sqlite3.connect(f"/data/skv/metadata_store/{db_name}.db", timeout=10)
    cur = conn.cursor()
    
    query = "SELECT event_id, time_str, essence, substr(raw_dialogue,1,300) FROM event_metadata WHERE 1=1"
    params = []
    
    if date_query:
        if len(date_query) == 16:  # YYYY-MM-DD HH:MM → +-2h
            query += " AND time_str >= ? AND time_str <= ?"
            params.append(date_query)
            try:
                dt = datetime.strptime(date_query, "%Y-%m-%d %H:%M")
                params.append((dt + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M"))
            except:
                params.append(date_query + ":99")
        elif len(date_query) == 10:  # YYYY-MM-DD → +-7 days
            query += " AND time_str >= ? AND time_str <= ?"
            params.append(date_query)
            try:
                dt = datetime.strptime(date_query, "%Y-%m-%d")
                params.append((dt + timedelta(days=7)).strftime("%Y-%m-%d"))
            except:
                params.append(date_query + "z")
        elif len(date_query) == 7:  # YYYY-MM → whole month
            query += " AND time_str LIKE ?"
            params.append(f"{date_query}%")
        else:
            query += " AND time_str LIKE ?"
            params.append(f"%{date_query}%")
    
    if event_prefix:
        query += " AND event_id LIKE ?"
        params.append(f"%{event_prefix}%")
    
    query += " ORDER BY event_id DESC LIMIT ?"
    params.append(limit)
    
    cur.execute(query, params)
    results = [{"event_id": eid, "time": ts, "essence": essence, "preview": raw[:200]} 
               for eid, ts, essence, raw in cur.fetchall()]
    conn.close()
    return {"results": results, "count": len(results)}
