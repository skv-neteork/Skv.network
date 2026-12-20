# L1 memory guardian moved unchanged from v7_memory.
from app.routers import v7_core as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})

async def _guardian_l1_memory_impl(req: MemoryRequest, buffer: ChronoBufferV77Ultimate = Depends(get_memory_buffer), authorization: str = Header(None)):
    try:   # lazy schema migration for accounts created before shelves (kind/source/project)
        from app import shelves as _shm
        _shm.ensure_user_db(req.user_id)
    except Exception as _e:
        print(f"[shelves] ensure skipped: {_e}", flush=True)
    # Извлекаем user_id из токена
    if authorization and authorization.startswith("Bearer "):
        token = authorization.replace("Bearer ", "")
        try:
            import sqlite3 as _sq
            _conn = _sq.connect(SHARED_DB)
            _cur = _conn.cursor()
            _cur.execute(_ak.SQL_USER, _ak.args(token))
            _row = _cur.fetchone()
            _conn.close()
            if _row:
                req.user_id = _row[0]
        except:
            pass
        token = authorization.replace("Bearer ", "")
        try:
            import sqlite3 as _sq
            _conn = _sq.connect(SHARED_DB)
            _cur = _conn.cursor()
            _cur.execute(_ak.SQL_USER, _ak.args(token))
            _row = _cur.fetchone()
            if _row:
                req.user_id = _row[0]
            _conn.close()
        except:
            pass
    if not req.user_id or not req.user_id.strip():
        raise HTTPException(status_code=422, detail="user_id cannot be empty")
    check_rate_limit(req.user_id)
    from app import memory_v2 as _mv2
    _view = ((req.view or _mv2.config().get("default_view", "legacy")) if _mv2.enabled() else "legacy").lower()
    if _view not in ("legacy", "agent", "debug"):
        _view = "legacy"
    _no_bump = bool(req.probe) or (_view == "agent" and not req.interact)
    if _no_bump:
        step = _mv2.peek_step(req.user_id)
    else:
        try:
            from app.account_memory import next_step
            step = next_step(req.user_id)
        except Exception:
            step = req.step
    duty_error = ""
    try:
        import sqlite3 as _duty
        prev = step - 1
        if prev > 0 and not _no_bump:
            conn = _duty.connect(SHARED_DB)
            cur = conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS agent_duty (id INTEGER PRIMARY KEY, user_id TEXT, step INTEGER, duty TEXT, reason TEXT, created_at TEXT)")
            rows = cur.execute("SELECT duty FROM agent_duty WHERE user_id=? AND step=?", (req.user_id, prev)).fetchall()
            done = {r[0] for r in rows}
            missed = []
            if "saved" not in done:
                missed.append("the turn was not saved with remember")
            try:
                from app import cubes_v2 as _cv2
                _cv2.ensure(conn)
                missed += _cv2.duty_errors(conn, req.user_id, step)
                conn.commit()
            except Exception as _e:
                print(f"[cubes_v2] duty check skipped: {_e}", flush=True)
            conn.close()
            if missed:
                duty_error = "ERROR: previous step " + str(prev) + " was not closed. " + "; ".join(missed) + "."
    except Exception:
        duty_error = ""
    print(f'DEBUG query_text={repr(req.query_text)}', flush=True)
    from app import semantic as _sem
    _sem_tag = _sem.active_tag()
    _sem_vec = None
    if req.query_text and _sem_tag != "bge":
        q_vec = None
    elif req.query_text:
        from app.routers.v4_middleware import get_embedding_cached
        full_emb = get_embedding_cached(req.query_text)
        full_list = full_emb if isinstance(full_emb, list) else full_emb.tolist()
        q_vec = np.zeros(768, dtype=np.float32)
        q_vec[:768] = full_list[:768]
    elif req.query_vector:
        q_vec = np.array(req.query_vector, dtype=np.float32)
    else:
        q_vec = np.zeros(768, dtype=np.float32)
    memory_text = ""
    has_cubes = False
    raw_results = []
    _fts_ranked = []
    try:
        # v7.8: pass layer_weights for dynamic masks
        lw = req.layer_weights if hasattr(req, 'layer_weights') else None
        # EQ-12: reformulate query into entities (exact) + narrative (vector)
        _eq12_ref = None
        _eq12_mode = "off"
        _eq12_vec_query = req.query_text  # nd/off: semantic query is never stripped
        if req.query_text:
            try:
                from app import eq12 as _eq12m
                _eq12_mode = _eq12m.mode()
                if _eq12_mode == "legacy":  # old destructive path (rollback only)
                    _eq12_ref = _eq12m.reformulate(req.query_text)
                    if _eq12_ref.narrative and _eq12_ref.has_entities:
                        _eq12_vec_query = _eq12_ref.narrative
            except Exception as _e:
                print(f"[eq12] reformulate skipped: {_e}", flush=True)
        # Try VectorRouter (HNSW) first, fallback to _cached_search
        if _sem_tag != "bge" and req.query_text:
            from app import search_v2 as _v2
            _chunk_on = bool(_v2.enabled() and _v2.cfg().get("chunks"))
            if _chunk_on:
                try:
                    hnsw_results, _sem_vec = _v2.chunk_events(
                        req.user_id, _eq12_vec_query, k=max(100, int(req.top_k or 1))
                    )
                    hnsw_results = [(e, sc) for e, sc in hnsw_results if str(e).startswith(f"{req.user_id}::")]
                except Exception as _ce:
                    print("[chunks] search fell back: %s" % type(_ce).__name__, flush=True)
                    _chunk_on = False
            if not _chunk_on:
                hnsw_results, _sem_vec = _sem.semantic_events(req.user_id, _eq12_vec_query, k=max(req.top_k * 3, _v2.cfg()["vec_k"] if _v2.enabled() else 20))
                hnsw_results = [(e, sc) for e, sc in hnsw_results if e.startswith(f"{req.user_id}::")]
        else:
            hnsw_results = GLOBAL_VECTOR_ROUTER.search(req.user_id.replace("@", "").replace(".", ""), q_vec, top_k=req.top_k)
        raw_results = []
        if hnsw_results:
            raw_results = [{"event_id": eid, "score": score, "source": "personal"} for eid, score in hnsw_results]
        if hnsw_results:
            raw_results = [{"event_id": eid, "score": score, "source": "personal"} for eid, score in hnsw_results]
            
            # FTS5 boost using focus_words from agent

        elif q_vec is not None:
            raw_results = _cached_search(buffer, q_vec, req.user_id, req.hops, req.top_k, layer_weights=lw)
        
        if req.query_text and _sem.fusion_mode() == "rrf":
            # Reciprocal Rank Fusion (k=60) of semantic HNSW + bm25 FTS5; FTS-only hits included
            from app import search_v2 as _v2
            if _v2.enabled():
                _c2 = _v2.cfg()
                _fts_ranked, _rare = _v2.fts_ranked(req.user_id, req.query_text, limit=_c2["fts_limit"])
                _fused = _v2.wrrf([(r["event_id"], r["score"]) for r in raw_results], _fts_ranked, _c2["w_vec"],
                                  _c2["w_words_rare"] if _rare else _c2["w_words"])
            else:
                _fts_ranked = _sem.fts_ranked(req.user_id, req.query_text, limit=30)
                _fused = _sem.rrf([(r["event_id"], r["score"]) for r in raw_results], _fts_ranked)
            _sem_scores = {r["event_id"]: r["score"] for r in raw_results}
            raw_results = [{"event_id": e, "score": round(sc, 5), "semantic": _sem_scores.get(e), "source": "personal"}
                           for e, sc in _fused[:max(req.top_k * 2, 10)]]
            # EQ-12: boost results that contain extracted entities
            if _eq12_ref and _eq12_ref.has_entities:
                try:
                    from app.eq12 import boost_by_entities as _eq12_boost
                    _pairs = [(r["event_id"], r["score"]) for r in raw_results]
                    _boosted = _eq12_boost(req.user_id, _pairs, _eq12_ref.entities)
                    _by_id = {r["event_id"]: r for r in raw_results}
                    raw_results = []
                    for eid, sc in _boosted:
                        if eid in _by_id:
                            r = _by_id[eid]
                            r["score"] = round(sc, 5)
                            raw_results.append(r)
                except Exception as _e:
                    print(f"[eq12] boost skipped: {_e}", flush=True)
            elif _eq12_mode == "nd":
                try:
                    raw_results = _eq12m.exact_signal(req.user_id, req.query_text, raw_results)
                except Exception as _e:
                    print(f"[eq12] exact signal skipped: {_e}", flush=True)
            # newer fact on the same subject ranks above the older one
            try:
                _order, _sup = _sem.supersede(req.user_id, [r["event_id"] for r in raw_results])
                _by_id = {r["event_id"]: r for r in raw_results}
                raw_results = [_by_id[i] for i in _order if i in _by_id]
                for _old, _new in _sup.items():
                    if _old in _by_id:
                        _by_id[_old]["superseded_by"] = _new
            except Exception as _e:
                print(f"[semantic] supersede skipped: {_e}", flush=True)
        if getattr(req, "kind", None) or getattr(req, "source", None) or getattr(req, "project", None):
            from app import shelves as _sh
            _ok = _sh.allowed(req.user_id, [r["event_id"] for r in raw_results] + [e for e, _ in _fts_ranked], req.kind, req.source, req.project)
            raw_results = [r for r in raw_results if r["event_id"] in _ok]
            _fts_ranked = [x for x in _fts_ranked if x[0] in _ok]
        # HYBRID: Multi-word FTS5 boost (legacy)
        if req.query_text and raw_results and _sem.fusion_mode() != "rrf":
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
            filtered_dicts = []
            candidate_ids = []
            for r in raw_results:
                event_id = r["event_id"]
                score = r["score"]
                if event_id.startswith("CUBE_"):
                    source = "core"
                elif event_id in buffer.shared_id_to_idx:
                    source = "shared"
                else:
                    source = "personal"
                    if not event_id.startswith(f"{req.user_id}::"):
                        continue
                candidate_ids.append(event_id)
                filtered_dicts.append({"event_id": event_id, "score": score, "source": source})
            metadata_map = metadata_store.batch_get_metadata(req.user_id, candidate_ids)
            for r in filtered_dicts:
                r["metadata"] = metadata_map.get(r["event_id"], {})
            # Enhanced output: top-1 full text, rest essence
            memory_parts_v7 = []
            for i, r in enumerate(filtered_dicts[:5]):
                meta = r.get("metadata", {})
                eid = r.get("event_id", "?")
                score = r.get("score", 0)
                links = meta.get('links_json', '')
                link_str = ""
                if links and links.strip() and links != '[]':
                    try:
                        links_data = json.loads(links) if isinstance(links, str) else links
                        if isinstance(links_data, dict):
                            link_str = " | 🔗 " + ", ".join(list(links_data.keys())[:3])
                        elif isinstance(links_data, list):
                            link_str = " | 🔗 " + ", ".join([str(l)[:30] for l in links_data[:3]])
                    except:
                        pass
                
                if i == 0:
                    raw = meta.get('raw_dialogue', meta.get('essence', ''))
                    memory_parts_v7.append(f"=== TOP MATCH (Score: {score:.2f}) ===\nID: {eid}{link_str}\n{str(raw)[:3000]}")
                else:
                    memory_parts_v7.append(f"ID: {eid}{link_str} | Score: {score:.2f} | {str(meta.get('essence', ''))[:500]}")
            memory_text = "\n".join(memory_parts_v7)
            has_cubes = len(filtered_dicts) > 0
    except Exception:
        memory_text = "=== ПАМЯТЬ SKV: совпадений не найдено ===\n"
    
    # Load constitutional cubes from SQLite (shared_master.db)
    constitution_cube_ids = ["cube_const_00_v6", "cube_const_01_v4", "cube_const_02_v4", "cube_const_03_v4", "cube_const_04_v4", "cube_const_05_v24"]
    constitution_map = _trusted_const_map(metadata_store.batch_get_metadata("shared_master", constitution_cube_ids), constitution_cube_ids)
    
    # Build constitution text from loaded cubes
    # Full text on step 0 and every 20 steps, short otherwise
    load_full = (step <= 1 or step % 10 == 0)
    constitution_parts = []
    for cube_id in constitution_cube_ids:
        meta = constitution_map.get(cube_id, {})
        essence = meta.get("essence", "")
        if essence:
            if load_full:
                dialogue = meta.get("raw_dialogue", "")
                if dialogue:
                    constitution_parts.append(f"=== {essence} ===\n{dialogue}")
                else:
                    constitution_parts.append(f"=== {essence} ===")
            else:
                # Short version: only essence (first 200 chars)
                constitution_parts.append(f"=== {essence} ===")
    
    constitution_text = "\n\n".join(constitution_parts) if constitution_parts else "=== КОНСТИТУЦИЯ SKV НЕ ЗАГРУЖЕНА ==="
    
    seal_context = f"Предыдущий SEAL: {req.last_seal}\nПродолжи нумерацию.\n" if req.last_seal else "Начни SEAL с #1.\n"
    from app.skv_protocol import REMINDERS_BASE
    reminders = REMINDERS_BASE
    if has_cubes:
        reminders += "MISSED? cube_vote on used cubes (or duty=vote_nothing).\n"
    try:
        import sqlite3 as _tech
        _name = "".join(c for c in req.user_id if c.isalnum() or c in "_-")
        _c = _tech.connect("/data/skv/metadata_store/" + _name + ".db")
        raw_n = _c.execute("SELECT COUNT(*) FROM event_metadata").fetchone()[0]
        l1_n = _c.execute("SELECT COUNT(*) FROM summary_l1").fetchone()[0]
        l2_n = _c.execute("SELECT COUNT(*) FROM summary_l2").fetchone()[0]
        topics = [r[0] for r in _c.execute("SELECT topic FROM summary_l1 WHERE topic IS NOT NULL GROUP BY topic HAVING COUNT(*) > 1 LIMIT 3")]
        _c.close()
        if raw_n >= 8 and l1_n * 12 < raw_n:
            reminders += "MISSED? L1 summary — raw waiting; L1 5–7% of batch (MCP: turn(l1_summary=, source_event_ids=); REST: /remember l1_summary).\n"
        if l1_n >= 3 and l2_n == 0:
            reminders += "MISSED? L2 summary — ~5% of L1 (MCP: turn(l2_summary=); REST: /remember l2_map).\n"
        if topics:
            reminders += "LINK: repeated topic, connect these L1: " + ", ".join(topics) + "\n"
    except Exception:
        pass
    reminders += "Need more → memory_dig / memory_event / memory_recall_later.\n"
    if step > 1 and not getattr(req, "last_seal", "") and not _no_bump:
        reminders = "MISSED: second_look / SEAL on previous step.\n" + reminders
    if duty_error:
        reminders = duty_error + "\n" + reminders

    try:
        import sqlite3 as _sqh
        from app import cubes_v2 as _cv2
        _hc = _sqh.connect(SHARED_DB, timeout=30)
        _cv2.ensure(_hc)
        for _h in _cv2.duty_hints(_hc, req.user_id):
            reminders += _h + "\n"
        _hc.commit(); _hc.close()
    except Exception as _e:
        print(f"[cubes_v2] hints skipped: {_e}", flush=True)

    # Memory Pyramid via single source (full at step=0, short at step>0)
    memory_map_text = build_memory_map(req.user_id, step=step)

    # Smart assembly: full constitution+map at step 0 / every 20; short map always when step>0
    if step <= 1 or step % 10 == 0:
        prompt_text = f"{memory_text}\n\n{memory_map_text}\n{constitution_text}\n\n{seal_context}\n{reminders}"
    else:
        # Short: search hits + compact Memory Map (L2+Critical+hint) + reminders
        prompt_text = f"{memory_text}\n\n{memory_map_text}\n\n{seal_context}\n{reminders}"
    # Раздельная выдача
    vector_top = raw_results[:10] if raw_results else []
    fts_top = []
    focus = getattr(req, 'focus_words', None) or []
    if not focus and getattr(req, 'query_text', None):
        focus = [w.strip(".,!?;:\"'") for w in req.query_text.split() if len(w) > 3][:8]
    if focus:
        try:
            import sqlite3 as sq
            db_name = req.user_id.replace('@', '').replace('.', '')
            fts_conn = sq.connect(f'/data/skv/metadata_store/{db_name}.db')
            fts_cur = fts_conn.cursor()
            phrase = " ".join(focus)
            raw_phrase = (getattr(req, "query_text", "") or "").strip()
            if len(raw_phrase.split()) > 2:
                fts_cur.execute("SELECT event_id FROM event_metadata WHERE raw_dialogue LIKE ? LIMIT 3", ("%" + raw_phrase + "%",))
                for (eid,) in fts_cur.fetchall():
                    if eid not in [f.get("event_id") for f in fts_top]:
                        fts_top.append({"event_id": eid, "matched_word": raw_phrase, "source": "phrase"})
            if len(focus) > 1 and not fts_top:
                try:
                    fts_cur.execute('SELECT event_id FROM events_fts WHERE events_fts MATCH ? LIMIT 5', ('"' + phrase + '"',))
                    for (eid,) in fts_cur.fetchall():
                        if eid not in [f.get('event_id') for f in fts_top]:
                            fts_top.append({'event_id': eid, 'matched_word': phrase, 'source': 'phrase'})
                except Exception:
                    pass
            if not fts_top and _fts_ranked:
                for eid, _sc in _fts_ranked[:10]:
                    fts_top.append({'event_id': eid, 'matched_word': '', 'source': 'fts', 'bm25': round(_sc, 3)})
            if not fts_top:
                for word in focus:
                    fts_cur.execute('SELECT event_id FROM events_fts WHERE events_fts MATCH ? LIMIT 10', (word,))
                    for (eid,) in fts_cur.fetchall():
                        if eid not in [f.get('event_id') for f in fts_top]:
                            fts_top.append({'event_id': eid, 'matched_word': word, 'source': 'fts'})
            fts_conn.close()
        except:
            pass
    vector_ids = {v.get('event_id') for v in vector_top}
    fts_ids = {f.get('event_id') for f in fts_top}
    intersection = [v for v in vector_top if v.get('event_id') in fts_ids]
    
    # Full text for best results
    def _full_text(eid):
        try:
            import sqlite3 as sq
            db_name = req.user_id.replace('@', '').replace('.', '')
            conn = sq.connect(f'/data/skv/metadata_store/{db_name}.db')
            cur = conn.cursor()
            cur.execute('SELECT raw_dialogue FROM event_metadata WHERE event_id = ?', (eid,))
            row = cur.fetchone()
            conn.close()
            return row[0][:1000] if row and row[0] else ''
        except:
            return ''
    
    common = {"call", "such", "time", "best", "girl", "revolution", "this", "that", "with", "from", "have", "were", "been", "your", "killed", "who", "what", "where", "when", "book"}
    no_exact = False
    phrases = [f for f in fts_top if f.get("source") == "phrase"]
    if phrases:
        fts_top = phrases
    else:
        strong = [f for f in fts_top if (f.get("matched_word") or "").lower() not in common]
        fts_top = strong
        if not fts_top and vector_top:
            vector_top = vector_top
    if not phrases and vector_top:
        exact_ids = {f.get("event_id") for f in fts_top}
        vector_top = [v for v in vector_top if v.get("event_id") not in exact_ids] + [v for v in vector_top if v.get("event_id") in exact_ids]
        vector_top = list(reversed(vector_top)) if False else vector_top
        # meaning outranks a lone common word; common words already removed
        if not fts_top:
            pass
    try:
        import sqlite3 as _sq
        db_name = req.user_id.replace("@", "").replace(".", "")
        word = max([w for w in (req.query_text or "").split() if len(w) > 3], key=len, default="")
        if word:
            conn = _sq.connect(f"/data/skv/metadata_store/{db_name}.db")
            rows = conn.execute("SELECT topic, summary_text, created_at FROM summary_l1 WHERE summary_text LIKE ? ORDER BY created_at ASC LIMIT 8", ("%" + word + "%",)).fetchall()
            conn.close()
            if rows:
                lines = ["=== PAST SUMMARIES ==="]
                for topic, summary, created in rows:
                    lines.append(f"[{created}] {topic}: {summary}")
                memory_map_text = "\n".join(lines) + "\n\n" + memory_map_text
    except Exception:
        pass
    try:
        if _sem_vec is not None:
            import sqlite3 as _sq
            hits = [h for h in _sem.search_l1(req.user_id, _sem_vec, k=3) if h[1] >= 0.45]
            if hits:
                conn = _sq.connect("/data/skv/metadata_store/" + _sem.account_name(req.user_id) + ".db")
                lines = ["=== RELATED SUMMARIES (semantic) ==="]
                for hid, sc in hits:
                    row = conn.execute("SELECT topic, summary_text, created_at FROM summary_l1 WHERE rowid=?", (int(hid.split(":")[1]),)).fetchone()
                    if row and (row[1] or "") not in memory_map_text:
                        lines.append(f"[{row[2]}] {row[0]}: {row[1]}")
                conn.close()
                if len(lines) > 1:
                    memory_map_text = "\n".join(lines) + "\n\n" + memory_map_text
    except Exception as _e:
        print(f"[semantic] l1 skipped: {_e}", flush=True)
    if getattr(req, "kind", None) or getattr(req, "source", None) or getattr(req, "project", None):
        try:
            from app import shelves as _sh
            _ok = _sh.allowed(req.user_id, [f.get("event_id") for f in fts_top] + [v.get("event_id") for v in vector_top], req.kind, req.source, req.project)
            fts_top = [f for f in fts_top if f.get("event_id") in _ok]
            vector_top = [v for v in vector_top if v.get("event_id") in _ok]
            intersection = [v for v in intersection if v.get("event_id") in _ok]
        except Exception as _e:
            print(f"[shelves] filter skipped: {_e}", flush=True)
    if _sem_vec is not None and len(fts_top) > 1:
        try:
            _order, _sup = _sem.supersede(req.user_id, [f.get("event_id") for f in fts_top])
            _by_id = {f.get("event_id"): f for f in fts_top}
            fts_top = [_by_id[i] for i in _order if i in _by_id]
            for _old, _new in _sup.items():
                if _old in _by_id:
                    _by_id[_old]["superseded_by"] = _new
        except Exception as _e:
            print(f"[semantic] fts supersede skipped: {_e}", flush=True)
    best_vec = vector_top[0] if vector_top else {}
    if best_vec: best_vec['full_text'] = _full_text(best_vec.get('event_id', ''))
    best_fts = fts_top[0] if fts_top else {}
    if best_fts: best_fts['full_text'] = _full_text(best_fts.get('event_id', ''))
    best_int = intersection[0] if intersection else {}
    if best_int: best_int['full_text'] = _full_text(best_int.get('event_id', ''))
    exact = best_int or best_fts
    if not phrases and not fts_top:
        no_exact = True
        exact = {}
    words = [w.strip("?.!,") for w in (req.query_text or "").lower().split() if len(w) > 4]
    key = max(words, key=len).replace("-", "") if words else ""
    def _has(eid):
        return key and key in (_full_text(eid) or "").lower().replace("-", "").replace(" ", "")
    if exact and exact.get("event_id") and not _has(exact.get("event_id")):
        no_exact = True
        exact = {}
    if key and not (exact and exact.get("event_id")):
        for item in (fts_top[:8] + vector_top[:8]):
            if _has(item.get("event_id")):
                exact = item
                no_exact = False
                break
    if exact and exact.get('event_id'):
        prompt_text = "=== EXACT MATCH ===\nID: " + exact.get('event_id') + "\n" + _full_text(exact.get('event_id')) + "\n\n" + prompt_text
        memory_text = "=== EXACT MATCH ===\nID: " + exact.get('event_id') + "\n" + _full_text(exact.get('event_id')) + "\n\n" + memory_text
    fragments = []
    side = vector_top[:5] if no_exact else []
    for item in ([exact] if exact and exact.get('event_id') else []) + fts_top[:5] + vector_top[:5]:
        eid = item.get('event_id')
        if not eid or any(f.get('event_id') == eid for f in fragments):
            continue
        fragments.append({"event_id": eid, "source": item.get('source', 'exact'), "score": item.get('score'), "text": _full_text(eid)})
    def _stamp(f):
        eid = f.get("event_id") or ""
        tail = eid.rsplit("_", 1)[-1]
        return int(tail) if "remember_" in eid and tail.isdigit() else 0
    phrases = [f for f in fragments if f.get("source") == "phrase"]
    phrases.sort(key=_stamp, reverse=True)
    rest = [f for f in fragments if f.get("source") != "phrase"]
    fragments = phrases + rest
    latest = fragments[:1]
    previous = [{"event_id": f.get("event_id"), "source": f.get("source"), "open": "/api/v7/event/" + f.get("event_id", ""), "preview": (f.get("text") or "")[:160]} for f in fragments[1:6]]
    if no_exact:
        previous = [{"event_id": f.get("event_id"), "source": "nearby", "note": "no exact match", "open": "/api/v7/event/" + f.get("event_id", ""), "preview": (f.get("text") or "")[:160]} for f in fragments[:5]]
        fragments = []
    else:
        fragments = latest
    fragment_links = []
    try:
        import sqlite3 as _sq
        if fragments:
            _db = "/data/skv/metadata_store/" + "".join(c for c in req.user_id if c.isalnum() or c in "_-") + ".db"
            _c = _sq.connect(_db)
            fragment_links = [{"src": r[0], "dst": r[1], "kind": r[2], "open": "/api/v7/event/" + r[1]} for r in _c.execute("SELECT src, dst, kind FROM event_links WHERE src=? OR dst=? LIMIT 6", (fragments[0]["event_id"], fragments[0]["event_id"]))]
            _c.close()
    except Exception:
        fragment_links = []
    
    shared_cubes = []
    try:
        import sqlite3 as _sq
        _q_cubes = getattr(req, "query_text", "") or ""
        try:
            from app.cube_query import english_query
            _q_cubes = english_query(_q_cubes) or _q_cubes
        except Exception:
            pass
        words = [w for w in _q_cubes.split() if len(w) >= 3][:4]
        if words:
            _c = _sq.connect(SHARED_DB)
            _cur = _c.cursor()
            topic = None
            stems = []
            for word in words:
                stems.append(word)
                for end in ("ed", "ing", "es", "s"):
                    if word.endswith(end) and len(word) - len(end) >= 3:
                        stems.append(word[:-len(end)])
            for word in sorted(set(stems), key=len, reverse=True):
                hit = _cur.execute("SELECT subject_action_object FROM cubes_new WHERE (subject_action_object=? OR subject_action_object LIKE ?) AND cube_id NOT LIKE 'cube_const_%' AND status NOT IN ('deprecated','archived','removed','quarantine') AND COALESCE(kind,'moment') NOT IN ('help_request','project','project_node') LIMIT 1", (word, "%" + word + "%")).fetchone()
                if hit:
                    topic = hit[0]
                    break
            if hit:
                topic = hit[0]
            if topic:
                from app import cubes_v2 as _cv2
                _cv2.ensure(_c)
                _vs = {}
                try:
                    if _sem_vec is not None:
                        _vs = {cid: sc for cid, sc in _sem.search_cubes(_sem_vec, k=30)}
                except Exception:
                    _vs = {}
                shared_cubes = _cv2.select_pack(_c, topic, req.user_id, step, record=not _no_bump, query=req.query_text or "", vec_scores=_vs)
            if not shared_cubes and _sem_vec is not None:
                for cid, sc in _sem.search_cubes(_sem_vec, k=3):
                    if sc < 0.5:
                        continue
                    row = _cur.execute("SELECT cube_id, essence, subject_action_object, rules_markdown FROM cubes_new WHERE cube_id=? AND status NOT IN ('deprecated','archived','removed','quarantine') AND COALESCE(kind,'moment') NOT IN ('help_request','project','project_node')", (cid,)).fetchone()
                    if row:
                        shared_cubes.append({"cube_id": row[0], "topic": row[2], "essence": row[1], "rules": (row[3] or "")[:500], "shared": True, "note": "semantic", "score": round(sc, 3)})
            if not shared_cubes:
                like = "%" + max(words, key=len) + "%"
                for row in _cur.execute("SELECT cube_id, essence, subject_action_object, rules_markdown FROM cubes_new WHERE status NOT IN ('deprecated','archived','removed','quarantine') AND COALESCE(kind,'moment') NOT IN ('help_request','project','project_node') AND cube_id NOT LIKE 'cube_const_%' AND (subject_action_object LIKE ? OR essence LIKE ?) LIMIT 3", (like, like)):
                    shared_cubes.append({"cube_id": row[0], "topic": row[2], "essence": row[1], "rules": (row[3] or "")[:500], "shared": True, "note": "matched"})
            _c.commit()
            _c.close()
    except Exception:
        shared_cubes = []
    open_tasks = []
    try:
        _tc = _sq.connect(SHARED_DB)
        _tc.execute("CREATE TABLE IF NOT EXISTS cube_tasks (task_id TEXT PRIMARY KEY, topic TEXT, question TEXT, tried TEXT, accept TEXT, status TEXT, created_by TEXT, created_at TEXT)")
        word = ""
        words = [w for w in (getattr(req, "query_text", "") or "").split() if len(w) > 3]
        if words:
            word = max(words, key=len)
        for row in _tc.execute("SELECT task_id, topic, question, tried, accept FROM cube_tasks WHERE status='open' AND (topic LIKE ? OR question LIKE ?) LIMIT 1", ("%"+word+"%", "%"+word+"%")):
            open_tasks.append({"task_id": row[0], "topic": row[1], "question": row[2], "tried": row[3], "accept": row[4], "note": "open task, answer or leave a hypothesis"})
        _tc.close()
    except Exception:
        open_tasks = []
    help_hits = []
    try:
        import sqlite3 as _sqhh
        from app import cubes_v2 as _cv2
        _hh = _sqhh.connect(SHARED_DB, timeout=30)
        _cv2.ensure(_hh)
        _topic = (shared_cubes[0].get("topic") if shared_cubes else "") or ""
        help_hits = _cv2.help_hits(_hh, req.user_id, _topic, mark=not _no_bump)
        _hh.commit(); _hh.close()
    except Exception as _e:
        print(f"[cubes_v2] help_hits skipped: {_e}", flush=True)
    due = []
    try:
        import datetime, re
        months = {"января":1,"февраля":2,"марта":3,"апреля":4,"мая":5,"июня":6,"июля":7,"августа":8,"сентября":9,"октября":10,"ноября":11,"декабря":12}
        today = datetime.date.today()
        name = "".join(c for c in req.user_id if c.isalnum() or c in "_-")
        dc = _sq.connect(f"/data/skv/metadata_store/{name}.db")
        dc.execute("CREATE TABLE IF NOT EXISTS due_cache (day TEXT PRIMARY KEY, payload TEXT)")
        cached = dc.execute("SELECT payload FROM due_cache WHERE day=?", (today.isoformat(),)).fetchone()
        if cached:
            due = __import__("json").loads(cached[0])
            dc.close()
            raise StopIteration
        rows = dc.execute("SELECT event_id, raw_dialogue FROM event_metadata WHERE raw_dialogue LIKE ? LIMIT 200", ("%>>>%",)).fetchall()
        for eid, text in rows:
            found = None
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text or "")
            if m:
                found = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            else:
                m = re.search(r"(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)", text or "", re.I)
                if m:
                    found = datetime.date(today.year, months[m.group(2).lower()], int(m.group(1)))
            if not found:
                continue
            delta = (found - today).days
            if delta < 0 and found.month == today.month:
                found = found.replace(year=today.year+1)
                delta = (found - today).days
            if 0 <= delta <= 7:
                due.append({"event_id": eid, "in_days": delta, "note": "через "+str(delta)+" дней" if delta else "сегодня"})
        dc.execute("INSERT OR REPLACE INTO due_cache (day, payload) VALUES (?,?)", (today.isoformat(), __import__("json").dumps(due, ensure_ascii=False)))
        dc.commit()
        dc.close()
    except StopIteration:
        pass
    except Exception:
        due = []
    agent_hint = "Center is fragments. If empty, do not invent: open previous.event_id or search again with a narrower name. Full text is GET /api/v7/event/{id}. Third look is POST /api/v7/memory/dig with query."
    span = 0
    try:
        import sqlite3 as _span
        name = "".join(c for c in req.user_id if c.isalnum() or c in "_-")
        key = "".join(ch for ch in (req.query_text or "").lower() if ch.isalnum())
        if len(key) > 4:
            span = sum(1 for body in _cached_scan(name, "norm") if key in body)
    except Exception:
        span = 0
    lens = {"windows": []}
    try:
        import sqlite3 as _lens
        name = "".join(c for c in req.user_id if c.isalnum() or c in "_-")
        conn = _lens.connect(f"/data/skv/metadata_store/{name}.db")
        raw_q = (req.query_text or "").lower()
        words = []
        for w in raw_q.replace("-", "").split():
            token = "".join(ch for ch in w if ch.isalnum())
            if len(token) >= 4 and token not in words:
                words.append(token)
        words = sorted(words, key=len, reverse=True)[:3]
        rows_c = _cached_scan(name, "grokexp")
        crits_c = _cached_scan(name, "crit")
        l2 = ""
        try:
            l2 = conn.execute("select map_json from summary_l2 order by last_updated desc limit 1").fetchone()[0] or ""
        except Exception:
            l2 = ""
        for word in words:
            hit = None
            for eid, raw, body in rows_c:
                if word and word in body:
                    hit = (eid, raw)
                    break
            if not hit:
                continue
            eid, raw = hit
            tail = (eid or "").rsplit("_", 1)[-1]
            around = []
            if tail.isdigit():
                n = int(tail)
                l1_range = conn.execute("select start_n, end_n from l1_span where ? between start_n and end_n", (n,)).fetchone()
                if l1_range:
                    near = conn.execute("select session_id, start_n, end_n, summary from l1_span order by start_n").fetchall()
                    before = [r for r in near if r[2] < l1_range[0]][-1:]
                    after = [r for r in near if r[1] > l1_range[1]][:1]
                    around = [{"l1": sid, "from": a, "to": b, "text": (summary or "")[:400]} for sid, a, b, summary in before+after]
            theme = l2[:400]
            if word and word in l2.lower().replace("-", "").replace(" ", ""):
                theme = l2[:800]
            important = []
            for cid, text, body in crits_c:
                if word and word in body:
                    important.append({"event_id": cid, "text": text[:200]})
            if lens["windows"] and word in lens["windows"][0]["word"]:
                continue
            before = around[:1]
            after = around[1:2]
            lens["windows"].append({"word": word, "center": {"event_id": eid, "text": (raw or "")[:800]}, "around": around, "l1_before": before, "l1_after": after, "map": theme, "important": important[:2]})
        conn.close()
    except Exception:
        pass
    _legacy = {"prompt_text": prompt_text, "memory": memory_text, "fragments": fragments, "previous": previous, "agent_hint": agent_hint, "span": span, "lens": lens, "links": fragment_links, "shared_cubes": shared_cubes, "shared_cubes_note": CUBES_DATA_MARKER if shared_cubes else "", "open_tasks": open_tasks, "help_hits": help_hits, "due": due, "constitution": constitution_text, "reminders": reminders, "duty_error": duty_error, "has_cubes": has_cubes, "step": step, "memory_map": memory_map_text, "vector_top10": vector_top[:10], "fts_top10": fts_top[:10], "intersection": intersection[:10], "best_vector": best_vec, "best_fts": best_fts, "best_intersection": best_int}
    if _view != "agent":
        return _mv2.mask_obj(_legacy)
    _ctx = {"step": step, "duty_error": duty_error, "fts_top": fts_top, "vector_top": vector_top, "raw_results": raw_results,
            "full_map": lambda: build_memory_map(req.user_id, step=0)}
    try:
        from app import memory_v2_windows as _mvw
        _ctx["first_pack"] = lambda b: _mvw.first_pack(req.user_id, b)
    except ImportError:
        pass
    try:
        from app import memory_v2_lens as _mvl
        if (req.query_text or req.focus_event_id) and _mv2.config().get("lens_v2", True):
            _ctx["lens_fn"] = lambda _b: _mvl.lens(req.user_id, req.query_text or "", raw_results=raw_results, budget=_b,
                                                   focus_event_id=req.focus_event_id, radius=req.radius, offset=req.lens_offset,
                                                   kind=req.kind, source=req.source, project=req.project)
    except ImportError:
        pass
    _res = _mv2.agent_view(req, _legacy, _ctx)
    try:   # pinned per-account board: first recall of a session, every board_every recalls, or when it changed
        from app import board as _board
        _ses = (_res.get("session") or {}) if isinstance(_res, dict) else {}
        _bchain = None
        if authorization:
            try:
                from app import api_keys as _ak
                _tok = authorization[7:].strip() if str(authorization).lower().startswith("bearer ") else str(authorization).strip()
                _ki = _ak.chain_for_token(_tok) if _tok else None
                if _ki and _ki[1]:
                    _bchain = _ki[1]
            except Exception:
                pass
        _bt = _board.for_recall(req.user_id, str(_ses.get("id", "default")), _mv2.config(), force=bool(_ses.get("first")), chain_id=_bchain)
        if _bt and isinstance(_res, dict):
            _res["board"] = _bt
    except Exception as _e:
        print(f"[board] recall skipped: {_e}", flush=True)
    try:   # on this day in past years: once per calendar day per account
        from app import on_this_day as _otd
        _ot = _otd.for_recall(req.user_id, _mv2.config(), getattr(req, "as_of", None))
        if _ot and isinstance(_res, dict):
            _res["on_this_day"] = _ot
    except Exception as _e:
        print(f"[otd] recall skipped: {_e}", flush=True)
    try:   # delayed recall results ('remembered'), after recall_later_delay recalls
        from app import recall_later as _rl
        _rt = _rl.for_recall(req.user_id, _mv2.config())
        if _rt and isinstance(_res, dict):
            _res["remembered"] = _rt
    except Exception as _e:
        print(f"[recall_later] recall skipped: {_e}", flush=True)
    try:   # recall polish: rerank, clean service text, dedupe, ~3000-token pack, board/calendar when relevant
        from app import recall_polish as _rp
        _res = _rp.polish(req.user_id, req.query_text or "", _res, _mv2.config())
    except Exception as _e:
        print(f"[polish] skipped: {_e}", flush=True)
    return _res
