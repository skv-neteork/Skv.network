"""/api/v7/search text path.

A missing or non-768 raw query_vector used to crash the worker (malloc in the old HNSW -> 502).
Text queries do not use that vector. They go through semantic.py. The live index is mml12
(paraphrase-multilingual-MiniLM-L12-v2, 384-d). A caller-supplied query_vector is still
rejected unless its length is 768. That check is the old guard, not the live embedding size.
"""
def _summary_chars():
    from app.search_v2 import SEARCH_SNIPPET_CHARS
    return SEARCH_SNIPPET_CHARS


def _text_search_core(uid, query, top_k=20, since=None, until=None, exclude_imports=False, source=None):
    if since or until or exclude_imports or (source and source.lower() != "events"):
        return filtered_search(uid, query, top_k, since, until, exclude_imports, source)
    from app import semantic as _sem
    from app import search_v2 as _v2
    if _v2.enabled():
        # question -> reformulate: name exact, narrative vector
        from app import q2s as _q2s
        qt = _q2s.qtype(query)
        fetch = max(int(top_k or 20) * 4, 40)
        if qt in ("when", "what", "where", "who", "how", "which", "how_many"):
            fused, _rare = _v2.name_and_meaning(uid, query, top_k=fetch)
        else:
            fused, _rare = _v2.hybrid(uid, query, top_k=fetch)
        fused = _blend_fused(uid, query, fused, top_k)
        out = _arch(uid, query, _out(uid, fused))
        if len(out) < 3 and len(_v2.query_terms(query)) > 1:   # any-term + morphology fallback for multi-word queries
            have = {o["event_id"] for o in out}
            out += [o for o in filtered_search(uid, query, top_k) if o["event_id"] not in have][:top_k - len(out)]
        return out
    sem = []
    try:
        sem, _v = _sem.semantic_events(uid, query, k=max(top_k, 20))
        sem = [(e, s) for e, s in sem if e.startswith(uid + "::")]
    except Exception as e:
        print(f"[search_text] semantic skipped: {e}", flush=True)
    fts = _sem.fts_ranked(uid, query, limit=30)
    fused = _sem.rrf(sem, fts)[:top_k]
    return _arch(uid, query, _out(uid, fused))


def _arch(uid, query, out):
    """Archive steps 1+2: real text for archived hits; old date / nothing found / unseen words -> event_archive keywords."""
    try:
        from app import archive_recall as _ar, search_v2 as _v2
        from app.memory_v2 import db_path
        import sqlite3
        c = sqlite3.connect(db_path(uid), timeout=10)
        try:
            for o in out:
                if _ar.is_marker(o.get("summary")):
                    t = _ar.full_text(c, o["event_id"])
                    if t:
                        o["summary"], o["source"] = "[archived] " + t[:_summary_chars()], "archive"
        finally:
            c.close()
        if not out or _ar.is_old(query) or _v2.missing_terms(uid, query):
            seen = {o["event_id"] for o in out}
            add = [{"event_id": a["event_id"], "score": a["score"], "source": "archive",
                          "summary": "[archived] " + a["snippet"], "metadata": {"time_str": a["time_str"], "archived": True}}
                         for a in _ar.search(uid, query, limit=5) if a["event_id"] not in seen]
            # every query word matched in the archive beats weak live hits; partial matches go last
            out = [x for x in add if x["score"] >= 0.99] + out + [x for x in add if x["score"] < 0.99]
    except Exception as e:
        print(f"[search_text] archive skipped: {e}", flush=True)
    return out


def _out(uid, fused):
    from app.recall_polish import _rows, clean, clip
    rows = _rows(uid, [e for e, _ in fused])
    out = []
    for e, sc in fused:
        r = rows.get(e)
        if not r:
            continue
        out.append({"event_id": e, "score": float(round(sc, 5)), "source": "personal",
                    "summary": clip(clean(r["raw"]), _summary_chars()), "metadata": {"time_str": r.get("time_str")}})
    return out


# ---- filtered search (2026-10-25): date window, imports/tests excluded, any-term + prefix morphology, relevance x recency, board notes ----
import re as _re, math as _math, time as _time, sqlite3 as _sq3
_TESTID = _re.compile(r"(chat_grok_test|sandbox_event|smoke|probe_)", _re.I)
_REL = _re.compile(r"^\s*(\d+)\s*([dhw])\s*$", _re.I)
TZ_H = 3   # account local (MSK) -> UTC for time_str


def _bound(v):
    """'3d' / '12h' / '2w' relative, or 'YYYY-MM-DD[ HH:MM]' local -> UTC 'YYYY-MM-DD HH:MM'."""
    if not v:
        return None
    v = str(v).strip()
    m = _REL.match(v)
    if m:
        sec = int(m.group(1)) * {"h": 3600, "d": 86400, "w": 604800}[m.group(2).lower()]
        return _time.strftime("%Y-%m-%d %H:%M", _time.gmtime(_time.time() - sec))
    for f in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            t = _time.mktime(_time.strptime(v[:16] if "%H" in f else v[:10], f)) - _time.timezone   # parse as UTC epoch
            return _time.strftime("%Y-%m-%d %H:%M", _time.gmtime(t - TZ_H * 3600))
        except Exception:
            continue
    return None


def _age_h(ts):
    try:
        return max(0.0, (_time.time() - (_time.mktime(_time.strptime(ts[:16], "%Y-%m-%d %H:%M")) - _time.timezone)) / 3600)
    except Exception:
        return 1e6


def topic_cover(query, text):
    """Fraction of query stems present in the event text. No stems -> 1.0."""
    stems = _stems(query)
    if not stems:
        return 1.0
    return _match(stems, query or "", text or "")


def blend_score(relevance, age_hours, cover, half_life=168.0):
    """Fresh on-topic text beats an old off-topic hit. An old on-topic hit still beats a fresh off-topic one.
    Off-topic (cover near 0) cannot spend a high semantic score to win.
    half_life stays 168 everywhere except a caller that passes another value."""
    try:
        rel = float(relevance)
    except (TypeError, ValueError):
        rel = 0.0
    try:
        age = float(age_hours)
    except (TypeError, ValueError):
        age = 1e6
    try:
        cov = float(cover)
    except (TypeError, ValueError):
        cov = 0.0
    if cov < 0.0:
        cov = 0.0
    if cov > 1.0:
        cov = 1.0
    if age < 0.0:
        age = 0.0
    try:
        life = float(half_life)
    except (TypeError, ValueError):
        life = 168.0
    if life <= 0:
        life = 168.0
    return rel * (0.15 + 0.85 * cov) * (0.45 + 0.55 * _math.exp(-age / life))


def _blend_fused(uid, query, fused, top_k, times=None):
    """Re-rank (event_id, score) on the full raw row, before the 300-character clip."""
    pairs = []
    for item in fused or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            pairs.append((item[0], item[1]))
    if not pairs:
        return []
    rows = {}
    try:
        from app.recall_polish import _rows
        rows = _rows(uid, [e for e, _ in pairs]) or {}
    except Exception as e:
        print("[search_text] blend rows skipped: %s" % type(e).__name__, flush=True)
        rows = {}
    times = times or {}
    ranked = []
    for eid, sc in pairs:
        row = rows.get(eid) or {}
        text = row.get("raw") or ""
        ts = row.get("time_str") or times.get(eid) or ""
        cover = topic_cover(query, text) if text else 1.0
        ranked.append((eid, blend_score(sc, _age_h(ts), cover)))
    ranked.sort(key=lambda x: -x[1])
    return ranked[:max(1, int(top_k or 20))]


def _expr(terms):
    parts = []
    for _t, s, _l in terms[:12]:
        s = s.replace('"', '')
        if not s:
            continue
        parts.append('"%s"' % s)
        if len(s) >= 5 and not _re.fullmatch(r"[A-Za-z0-9_]+", s):
            parts.append('"%s"*' % s[:max(4, len(s) - 2)])   # morphology fallback (ошибк* -> ошибка/ошибки/ошибкой)
    return " OR ".join(parts)


def _board(uid, query, top_k):
    from app import search_v2 as _v2
    stems = [s for _, s, _ in _v2.query_terms(query)]
    c = _sq3.connect(_v2._db(uid), timeout=10)
    try:
        rows = c.execute("SELECT item_id, kind, title, body, status, updated_at FROM board_items WHERE COALESCE(removed,0)=0").fetchall()
    except Exception:
        rows = []
    finally:
        c.close()
    out = []
    for iid, kind, title, body, st, up in rows:
        txt = "%s %s" % (title or "", body or "")
        low = txt.lower()
        st_txt = set(_v2.stem_text(txt).split())
        hit = sum(1 for s in stems if s in st_txt or (len(s) >= 5 and any(w.startswith(s[:max(4, len(s) - 2)]) for w in st_txt)))
        if query.strip().lower() in low:
            hit += len(stems) + 1
        if hit:
            sc = hit / max(1, len(stems)) * (1 + 0.6 * _math.exp(-_age_h(up or "") / 72))
            out.append({"event_id": "board:%s" % iid, "score": round(sc, 5), "source": "board",
                        "summary": ("[board %s/%s] " % (kind, st) + txt.strip())[:_summary_chars()], "metadata": {"time_str": up}})
    out.sort(key=lambda x: -x["score"])
    return out[:top_k]


def filtered_search(uid, query, top_k=20, since=None, until=None, exclude_imports=False, source=None):
    from app import search_v2 as _v2, semantic as _sem
    src = (source or "events").lower()
    if src in ("board", "notes", "board_notes"):
        return _board(uid, query, top_k)
    # B11: an explicit window is the candidate set. Do not take a global top-600 and then drop dates.
    if since or until:
        from app.search_window import run as _window_run
        pack = _window_run(uid, query or "", since=since, until=until, budget=10 ** 9,
                           limit=max(1, int(top_k or 20)), offset=0, exclude_imports=exclude_imports,
                           always_rank=bool((query or "").strip()))
        out = []
        for h in pack.get("hits") or []:
            out.append({"event_id": h.get("id"), "score": float(h.get("score") or 0.0), "source": "personal",
                        "summary": (h.get("content") or "")[:_summary_chars()], "metadata": {"time_str": h.get("date")}})
        if src == "all":
            out = sorted(out + _board(uid, query, max(3, top_k // 3)), key=lambda x: -x["score"])[:top_k]
        return out[:top_k]
    lo, hi = _bound(since), _bound(until)
    c = _sq3.connect(_v2._db(uid), timeout=10)
    try:
        _v2.sync(c)
        meta = {}
        for eid, ts, kind, head in c.execute("SELECT event_id, time_str, kind, substr(raw_dialogue,1,12) FROM event_metadata"):
            if lo and (ts or "") < lo:
                continue
            if hi and (ts or "") > hi:
                continue
            if exclude_imports and ((kind or "") == "import" or (head or "").startswith("[archived]") or _TESTID.search(eid or "")):
                continue
            meta[eid] = ts or ""
        terms = _v2.query_terms(query)
        fts, fseen = [], set()
        ex = _expr(terms)
        if ex and meta:
            for eid, sc in c.execute("SELECT event_id, bm25(events_fts_stem) FROM events_fts_stem WHERE events_fts_stem MATCH ? "
                                     "ORDER BY bm25(events_fts_stem) LIMIT 3000", (ex,)):
                if eid in meta and eid not in fseen:
                    fseen.add(eid); fts.append((eid, -sc))
                    if len(fts) >= 80:
                        break
    finally:
        c.close()
    sem = []
    try:
        s0, _v = _sem.semantic_events(uid, query, k=600)
        sem = [(e, s) for e, s in s0 if e in meta][:80]
    except Exception as e:
        print(f"[search_text] filtered semantic skipped: {e}", flush=True)
    fused = list(_v2.wrrf(sem, fts, 1.0, 1.2))
    ranked = _blend_fused(uid, query, fused, top_k, times=meta)
    out = _out(uid, ranked)
    if src == "all":
        out = sorted(out + _board(uid, query, max(3, top_k // 3)), key=lambda x: -x["score"])[:top_k]
    return out


# ---- 2026-11-01: line-aware over-fetch + critical / vault metadata in search ----
# 1) memory lines: semantic/FTS indexes are not line-shadowed, the middleware drops foreign hits AFTER top_k was cut,
#    so a key on a non-main line got 0-1 of top_k hits. Over-fetch and drop foreign ids before cutting.
# 2) critical facts (critical_auto) and the vault are separate stores: search now also matches their NON-SECRET
#    metadata (kind / value of a critical fact; vault name, kind, note, domains, and the scrubbed context around the
#    [vault:name] reference). A vault value is never read here (no decrypt; vault.listing() has no value column).
def _line_ctx():
    try:
        from app import memory_lines as _ml
        return _ml.LINE_CTX.get()
    except Exception:
        return None


def _visible(ctx, eid):
    if not ctx or not isinstance(eid, str) or "::" not in eid:
        return True
    ids = ctx.get("_idset")
    if ids is None:
        ids = ctx["_idset"] = set(ctx.get("ids") or [])
    return (eid not in ids) if ctx.get("mode") == "deny" else (eid in ids)


def _stems(query):
    from app import search_v2 as _v2
    return [st for _, st, _ in _v2.query_terms(query)]


def _need(stems):
    """2 terms -> both; 3+ -> 2/3; metadata rows are short, one generic word ("account") is not a match."""
    return 1.0 if len(stems) <= 2 else 0.6


def _match(stems, query, text):
    from app import search_v2 as _v2
    if not stems or not text:
        return 0.0
    st_txt = set(_v2.stem_text(text).split())
    hit = sum(1 for s in stems if s in st_txt or (len(s) >= 5 and any(w.startswith(s[:max(4, len(s) - 2)]) for w in st_txt)))
    if query.strip().lower() in text.lower():
        hit = len(stems)
    return hit / len(stems)


def _critical_hits(uid, query, stems, ctx, limit=3):
    from app import search_v2 as _v2
    out = []
    try:
        c = _sq3.connect("file:" + _v2._db(uid) + "?mode=ro", uri=True, timeout=10)   # ro -> line-shadowed view
    except Exception:
        return out
    try:
        rows = c.execute("SELECT kind, value, context, event_id, time_str FROM critical_auto").fetchall()
    except Exception:
        rows = []
    finally:
        c.close()
    for kind, value, cx, eid, ts in rows:
        if not _visible(ctx, eid):
            continue
        try:
            from app.critical_auto import is_junk as _junk
            if _junk(kind, value, cx):
                continue
        except Exception:
            pass
        f = _match(stems, query, "%s %s %s" % (kind or "", value or "", cx or ""))
        if f >= _need(stems):
            out.append(((f, ts or ""), {"event_id": eid or "critical:%s" % (value or "")[:40], "score": f, "source": "critical",
                            "summary": ("[critical %s] %s — %s" % (kind, value, cx or ""))[:_summary_chars()], "metadata": {"time_str": ts}}))
    out.sort(key=lambda x: x[0], reverse=True)
    return [o for _, o in out[:limit]]


def _vault_hits(uid, query, stems, limit=3):
    out = []
    try:
        from app import vault as _vault
        items = _vault.listing(uid)
    except Exception:
        return out
    ctxs = {}
    eids = [i.get("from_event") for i in items if i.get("from_event")]
    if eids:
        try:
            from app.recall_polish import _rows
            rows = _rows(uid, eids)
            for i in items:
                raw = (rows.get(i.get("from_event")) or {}).get("raw") or ""
                ref = "[vault:%s]" % i["name"]
                k = raw.find(ref)
                if k >= 0:   # memory text is already scrubbed: only the reference sits there, never the value
                    ctxs[i["name"]] = _re.sub(r"\s+", " ", raw[max(0, k - 90):k + len(ref) + 60]).strip()
        except Exception as e:
            print(f"[search_text] vault ctx skipped: {e}", flush=True)
    for i in items:
        cx = ctxs.get(i["name"], "")
        doms = ",".join(i.get("allowed_domains") or [])
        f = _match(stems, query, "vault secret %s %s %s %s %s" % (i["name"].replace("_", " "), i.get("kind") or "", i.get("note") or "", doms, cx))
        if f >= _need(stems):
            s = "[vault] %s stored as [vault:%s]%s%s — value hidden; use it via vault inject/reveal, never paste it" % (
                i.get("kind") or "secret", i["name"], (" (domains: %s)" % doms) if doms else "", (" — context: " + cx) if cx else "")
            out.append(((f, 1 if cx else 0, i.get("updated_at") or ""), {"event_id": i.get("from_event") or "vault:%s" % i["name"], "score": f, "source": "vault",
                            "summary": s[:_summary_chars()], "metadata": {"time_str": i.get("updated_at")}}))
    out.sort(key=lambda x: x[0], reverse=True)
    return [o for _, o in out[:limit]]


def _fmt_drive_size(n: int) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}MB"
    if n >= 1_000:
        return f"{n / 1_000:.0f}KB"
    return f"{n}B"


def _drive_hits(uid, query, limit=3):
    """T177: Ultra-compact Drive hits (<=3 hits, <=220 chars each, strictly chain-isolated)."""
    cap = max(1, min(int(limit or 3), 3))
    try:
        from app import drive_files as _df
        pair = _df.CALL_CHAIN.get()
        if not pair or str(pair[0]).lower() != str(uid or "").lower():
            return []
        hits = _df.search(uid, pair[1], query, limit=cap)
    except Exception as exc:
        print(f"[search_text] drive skipped: {type(exc).__name__}", flush=True)
        return []
    out = []
    for hit in hits[:cap]:
        fid = str(hit.get("drive_file_id") or "")
        name = str(hit.get("name") or "file")[:40]
        kind = str(hit.get("media_kind") or "file")
        sz = _fmt_drive_size(hit.get("size") or 0)
        loc = str(hit.get("locator") or "").strip()
        loc_s = f" @{loc}" if loc else ""
        link = str(hit.get("web_link") or "").strip()
        raw_snip = " ".join(str(hit.get("snippet") or hit.get("description") or hit.get("memory_text") or "").split())
        prefix = f"[drive:{fid}] {name} ({kind}, {sz}){loc_s}: "
        suffix = f" | {link}" if link else ""
        room = max(20, 220 - len(prefix) - len(suffix))
        snip = raw_snip if len(raw_snip) <= room else (raw_snip[: max(1, room - 1)].rstrip() + "…")
        summary = (prefix + snip + suffix)[:220]
        out.append({
            "event_id": hit.get("event_id") or ("drive:" + fid),
            "score": hit.get("score") or 0,
            "source": "drive",
            "summary": summary,
            "metadata": {"time_str": hit.get("scanned_at") or "", "locator": loc, "web_link": link},
        })
    return out


def text_search(uid, query, top_k=20, since=None, until=None, exclude_imports=False, source=None):
    # Line scope is applied inside FTS/vector retrieval (search_v2 / search_line). A post-cut
    # filter remains as a safety net so a missed candidate never leaks a foreign line.
    ctx = _line_ctx()
    from app import q2s as _q2s   # 2026-11-02 Q2S: question -> statement forms (flag search_config q2s; off = _text_search_core)
    out = _q2s.text_core(uid, query, top_k, since, until, exclude_imports, source)
    if ctx:
        out = [o for o in out if _visible(ctx, o.get("event_id"))]
    out = out[:top_k]
    src = (source or "events").lower()
    if src in ("events", "all") and not (since or until):
        try:
            stems = _stems(query)
            have = {o.get("event_id") for o in out}
            top = max([float(o.get("score") or 0) for o in out] or [1.0]) or 1.0
            extra = [x for x in _critical_hits(uid, query, stems, ctx) + _vault_hits(uid, query, stems) + _drive_hits(uid, query) if x["event_id"] not in have or x["source"] in ("vault", "drive")]
            for x in extra:
                x["score"] = round(top * (0.6 + 0.35 * x["score"]), 5)   # full match ranks near the best event hit
            if extra:
                keep = max(0, top_k - len(extra)) if len(out) >= top_k else len(out)
                out = sorted(out[:keep] + extra, key=lambda x: -float(x.get("score") or 0))
        except Exception as e:
            print(f"[search_text] critical/vault skipped: {e}", flush=True)
    return out
