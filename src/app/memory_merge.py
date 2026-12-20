import os
import re


def enabled():
    """SKV_MEMORY_V2=1 enables the unified `memory` block on turn responses."""
    raw = (os.environ.get("SKV_MEMORY_V2", "0") or "0").strip().lower()
    return raw in ("1", "on", "true", "yes")


def _short_ev(eid):
    s = str(eid or "").strip()
    if s.startswith("ev:"):
        s = s[3:].strip()
    return s.split("::")[-1] if "::" in s else s


def _norm_date(raw):
    s = str(raw or "").strip()
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    return m.group(0) if m else s[:10]


def _clean_text(text):
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    # Strip trailing [ev:...] already embedded by _compact_facts so it is not duplicated
    s = re.sub(r"\s*\[ev:[^\]]+\]\s*$", "", s).strip()
    return _qa_lead_answer(s)


_QA_RE = re.compile(r"^Q:\s*(.*?)(?:^|\s)A:\s*(.*)$", re.S)
_SKV_SEAL_RE = re.compile(r"\s*🔐\s*SKV\b.*$")


def _qa_lead_answer(s, q_chars=40):
    """Recap events are stored as 'Q: <user> A: <answer> 🔐 SKV ... [ev:..]'.

    Lead with the answer and keep the question as a short suffix; drop the SKV seal.
    Non-Q/A text is returned unchanged.
    """
    m = _QA_RE.match(s)
    if not m:
        return s
    q, a = m.group(1).strip(), m.group(2)
    a = _SKV_SEAL_RE.sub("", a).strip()
    a = re.sub(r"\s*\[ev:[^\]]+\]\s*$", "", a).strip()
    if q:
        q = q if len(q) <= q_chars else q[: q_chars - 1].rstrip() + "…"
    if not a:
        return ("Q: %s" % q) if q else s
    if q:
        return "%s (на: %s)" % (a, q)
    return a


# Text after the [mN ev:…] header. The old whole-line budget of 130 left about 80–100 characters.
HIT_SNIPPET_CHARS = 240


def build_memory(facts=None, list_a=None, list_b=None, query="", search_as="",
                 max_hits=10, line_chars=None, b_floor=0.45, star_cos=0.55,
                 star_rel=0.7, max_stars=3, rrf_k=60, topics=None, turn_mode="work",
                 links_user="", links_path=None, links_topic="general"):
    """Merge facts + ctx list_a + ctx list_b via RRF into one compact `memory` dict.

    Returns (memory_dict, short_map, alias_facts):
      - memory_dict: {"hits": [...], "shown": N, "pool": M, ...}
      - short_map: {"m1": full_event_id, ...} for ctx_v2.save_map / +mN expand
      - alias_facts: first 3 items as [{"ev", "time", "fact"}] for non-compact REST alias
    """
    chat = turn_mode == "chat"   # revised 13.12: chat keeps a reduced memory search (personal-first)
    if chat:
        max_hits = min(int(max_hits), 5)
    facts = [f for f in (facts or []) if isinstance(f, dict)]
    list_a = [r for r in (list_a or []) if isinstance(r, dict)]
    list_b = [r for r in (list_b or []) if isinstance(r, dict)]

    # Filter list_b by b_floor when cos is present
    kept_b = []
    for r in list_b:
        cos = r.get("cos")
        if cos is not None:
            try:
                if float(cos) < float(b_floor):
                    continue
            except (TypeError, ValueError):
                pass
        kept_b.append(r)

    top_fact_score = 0.0
    for f in facts:
        try:
            sc = float(f.get("score") or 0.0)
            if sc > top_fact_score:
                top_fact_score = sc
        except (TypeError, ValueError):
            pass

    pool = {}

    def _upsert(raw_eid, text, dt, rank_key, rank_val, star=False, tp=None):
        sev = _short_ev(raw_eid)
        if not sev:
            return
        full_eid = str(raw_eid or sev).strip()
        if full_eid.startswith("ev:"):
            full_eid = full_eid[3:].strip() or sev
        rec = pool.get(sev)
        if rec is None:
            rec = {
                "sev": sev,
                "full_eid": full_eid,
                "text": _clean_text(text),
                "date": _norm_date(dt),
                "ranks": {},
                "star": bool(star),
            }
            pool[sev] = rec
        else:
            if "::" in full_eid and "::" not in rec["full_eid"]:
                rec["full_eid"] = full_eid
            if not rec["text"] and text:
                rec["text"] = _clean_text(text)
            if not rec["date"] and dt:
                rec["date"] = _norm_date(dt)
            if star:
                rec["star"] = True
        if tp is not None:
            rec["topics"] = tp
        if rank_key not in rec["ranks"]:
            rec["ranks"][rank_key] = rank_val

    for idx, f in enumerate(facts, 1):
        eid = f.get("event_id") or f.get("ev") or ""
        text = f.get("fact") or f.get("summary") or f.get("text") or ""
        dt = f.get("time") or f.get("date") or ""
        is_star = False
        if f.get("score") is not None and top_fact_score > 0:
            try:
                is_star = float(f["score"]) >= star_rel * top_fact_score
            except (TypeError, ValueError):
                is_star = False
        elif f.get("cos") is not None:
            try:
                is_star = float(f["cos"]) >= star_cos
            except (TypeError, ValueError):
                is_star = False
        _upsert(eid, text, dt, "facts", idx, star=is_star, tp=f.get("_tp"))

    for idx, r in enumerate(list_a, 1):
        eid = r.get("event_id") or r.get("ev") or ""
        text = r.get("text") or r.get("summary") or ""
        dt = r.get("date") or r.get("time") or ""
        is_star = False
        if r.get("cos") is not None:
            try:
                is_star = float(r["cos"]) >= star_cos
            except (TypeError, ValueError):
                is_star = False
        _upsert(eid, text, dt, "ctx_a", idx, star=is_star, tp=r.get("_tp"))

    for idx, r in enumerate(kept_b, 1):
        eid = r.get("event_id") or r.get("ev") or ""
        text = r.get("text") or r.get("summary") or ""
        dt = r.get("date") or r.get("time") or ""
        is_star = False
        if r.get("cos") is not None:
            try:
                is_star = float(r["cos"]) >= star_cos
            except (TypeError, ValueError):
                is_star = False
        _upsert(eid, text, dt, "ctx_b", idx, star=is_star, tp=r.get("_tp"))

    def _rrf(rec):
        return sum(1.0 / (rrf_k + rk) for rk in rec["ranks"].values())

    want = {t for t in (topics or []) if t and t != "general"}
    if want:   # T93-TOPICS: drop other-topic hits when >= 2 match (fallback keeps all); matches rank first
        try:
            from app.topics import filter_by_topic
            keep = {id(r) for r in filter_by_topic(list(pool.values()), want)}
            for k in [k for k, r in pool.items() if id(r) not in keep]:
                del pool[k]
        except Exception:
            pass

    lw_by_sev = {}
    if links_user:   # T93-LINKS: hide superseded/wrong rows, boost/penalize by learned links (flag SKV_LINKS_V1)
        try:
            from app import memory_links as _ml
            if _ml.enabled():
                kept = _ml.adjust_candidates(links_user, list(pool.values()), links_topic, path=links_path)
                if not kept or all("_lw" in c for c in kept):
                    lw_by_sev = {c.get("sev"): c.get("_lw", 0.0) for c in kept}
                    for k in [k for k, r in pool.items() if r.get("sev") not in lw_by_sev]:
                        del pool[k]
        except Exception:
            lw_by_sev = {}

    def _link_factor(rec):
        if not lw_by_sev:
            return 1.0
        from app.memory_links import rank_factor
        return rank_factor(lw_by_sev.get(rec.get("sev"), 0.0))

    def _off_topic(rec):
        tp = rec.get("topics")
        return 0 if (want and tp and set(tp) & want) else (1 if want else 0)

    ranked = sorted(
        pool.values(),
        key=lambda rec: (_off_topic(rec), -_rrf(rec) * _link_factor(rec), not rec["star"], min(rec["ranks"].values())),
    )
    if chat:
        try:
            from app.topics import chat_rank
            ranked = chat_rank(ranked)
        except Exception:
            pass
    chosen = ranked[:max_hits]

    hits = []
    short_map = {}
    alias_facts = []
    stars_used = 0
    for i, rec in enumerate(chosen, 1):
        sid = "m%d" % i
        short_map[sid] = rec["full_eid"]
        mark = "  "
        if rec["star"] and stars_used < max_stars:
            mark = "★ "
            stars_used += 1
        head = "%s[%s ev:%s%s] " % (
            mark,
            sid,
            rec["sev"],
            (" " + rec["date"]) if rec["date"] else "",
        )
        if line_chars is None:
            avail = HIT_SNIPPET_CHARS
        else:
            avail = max(16, int(line_chars) - len(head))
        body = rec["text"]
        if len(body) > avail:
            body = body[: max(1, avail - 1)].rstrip() + "…"
        hits.append(head + body)
        if len(alias_facts) < 3:
            alias_facts.append({
                "ev": rec["sev"],
                "time": rec["date"],
                "fact": rec["text"],
            })

    mem = {
        "hits": hits,
        "shown": len(hits),
        "pool": len(pool),
    }
    if not hits or stars_used == 0:
        q = (str(search_as or "").strip() or str(query or "").strip())[:120]
        q_esc = q.replace('"', '\\"')
        mem["search_options"] = [
            'memory_search(query="%s", time="unknown")' % q_esc,
            'memory_recall_later(query="%s")' % q_esc,
        ]
    return mem, short_map, alias_facts
