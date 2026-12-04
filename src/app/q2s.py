"""Q2S (2026-11-02): search a QUESTION the way its answer was written.

Vector search of "What do Melanie's kids like?" misses "They were stoked for the dinosaur exhibit" (rank 43-157);
the statement form finds it. Bench /data/skv/q2s (eval5.json; hit@5 raw -> Q2S):
  - questions: raw hybrid + rule forms (undo EN do-support/inversion, wh-strip RU/DE/ES/FR), RRF sum:
    LoCoMo EN 65% -> 67%, MRR 0.45 -> 0.51; and every question uses hybrid instead of the
    name_and_meaning route (that route: 42% hit@5 on the same 144 questions);
  - agent-supplied search_as (forms by the calling model): hybrid(raw)x0.3 + max over forms:
    cross-lingual RU/DE/ES 19% -> 26%, Deniz RU/EN MRR 0.54 -> 0.60-0.65, LoCoMo EN 65% -> 58-61% (small loss);
  - server cheap-LLM rewrite: no gain -> off (q2s_llm).

Switch: /data/skv/search_config.json "q2s": true|false (read on every call, no restart);
env SKV_Q2S=0 forces off. Off -> search_text._text_search_core exactly as before.
Rollback: /root/skv-core/rollback_q2s.sh
Q2S-PRON sub-flag "q2s_pron" (app/q2s_pron.py): names -> exact entity set, question -> short pronoun event forms
searched by vector inside it; an event that >=2 forms agree on (top-5 in each) is lifted to rank 4
(never above the top 3 of this RRF). Off -> exactly the Q2S above.
Rollback: rollback_q2s.sh pron-off (instant) | rollback_q2s.sh pron (remove hook + module)
"""
import os, re, json, time, contextvars, hashlib, sqlite3

SEARCH_AS = contextvars.ContextVar("q2s_search_as", default=None)
# Last 1-2 user replies for a short follow-up. Separate from search_as. Empty for a long message.
CONTEXT = contextvars.ContextVar("q2s_context", default=None)
CFG = "/data/skv/search_config.json"
DEF = {"q2s": False, "q2s_rules": True, "q2s_llm": False, "q2s_model": "google/gemini-2.5-flash-lite", "q2s_timeout_s": 1.5,
       "q2s_w_raw": 1.0, "q2s_w_raw_agent": 0.3, "q2s_w_rules": 1.0, "q2s_w_agent": 1.0, "q2s_w_llm": 0.8, "q2s_w_context": 0.25,
       "q2s_fuse_agent": "max", "q2s_fuse_rules": "sum",
       "q2s_pron": False, "q2s_forms_nf": None,
       # GB-31 cross-language expansion: one cheap-model call (cached) gives the query in the other language
       # (RU<->EN) and a synonym form. Fused as one extra list (max over the forms). env SKV_Q2S_XL=0 turns it off.
       "q2s_xl": False, "q2s_xl_model": "google/gemini-2.5-flash-lite", "q2s_xl_timeout_s": 1.2, "q2s_w_xl": 0.6}
CACHE = "/data/skv/metadata_store/q2s_cache.db"
_cfg_cache = {"m": None, "v": dict(DEF)}
STATS = {"agent": 0, "rules": 0, "llm": 0, "context": 0, "skip": 0, "err": 0}


def cfg():
    try:
        m = os.path.getmtime(CFG)
        if m != _cfg_cache["m"]:
            v = dict(DEF); v.update(json.load(open(CFG)))
            _cfg_cache.update(m=m, v=v)
    except Exception:
        pass
    return _cfg_cache["v"]


def enabled():
    if (os.environ.get("SKV_Q2S") or "").strip().lower() in ("0", "off", "false", "no"):
        return False
    return bool(cfg().get("q2s"))


def sanitize(search_as, query=""):
    """Agent forms: list or 'a | b' / newline string -> max 3 clean statements <= 160 chars."""
    if not search_as:
        return []
    if isinstance(search_as, str):
        s = search_as.strip()
        if s.startswith("["):
            try:
                search_as = json.loads(s)
            except Exception:
                search_as = [s]
        else:
            search_as = re.split(r"\s*(?:\n|\|)\s*", s)
    out, seen = [], {(query or "").strip().lower()}
    for f in search_as if isinstance(search_as, (list, tuple)) else []:
        f = re.sub(r"[`*_#>\[\]{}]", " ", str(f or ""))
        f = re.sub(r"\s+", " ", f).strip(" -\"'")[:160]
        if len(f) >= 3 and f.lower() not in seen:
            seen.add(f.lower()); out.append(f)
        if len(out) >= 3:
            break
    return out


# ---------------- rules (no LLM) ----------------
import re
_WH = r"(what|when|where|who|whom|whose|which|why|how|what kind of|what type of|what types of|how many|how much|how long|how often)"
_AUX = r"(did|do|does|is|are|was|were|has|have|had|can|could|will|would|should)"
_EN_Q = re.compile(r"^\s*" + _WH + r"((?:\s+\w+){0,3}?)\s+" + _AUX + r"\s+(.+?)\s*\??\s*$", re.I)
_EN_Q2 = re.compile(r"^\s*" + _AUX + r"\s+(.+?)\s*\??\s*$", re.I)
_WH_ANY = re.compile(r"^\s*(what|when|where|who|which|why|how)\b\s*", re.I)
_RU_WH = re.compile(r"\b(что|чего|чем|когда|где|куда|откуда|кто|кого|кому|как|почему|зачем|сколько|какой|какая|какое|какие|каким|какую|какого|ли|же)\b", re.I)
_DE_WH = re.compile(r"^\s*(was|wann|wo|woher|wohin|wer|wen|wem|wie|warum|welche[rsnm]?|wieviel)\b\s*", re.I)
_ES_WH = re.compile(r"^\s*[¿¡]?\s*(qué|que|cuándo|cuando|dónde|donde|quién|quien|cómo|como|por qué|cuál|cual|cuánto|cuántos|cuántas)\b\s*", re.I)
_FR_WH = re.compile(r"^\s*(qu'est-ce que|que|quand|où|qui|comment|pourquoi|quel|quelle|quels|quelles|combien)\b\s*", re.I)
# per-language question-type table (B10): same routes as who/what/when/where/why/how/how-many/which
_QTYPE = [
    ("when", re.compile(r"^\s*(when|когда|wann|cuándo|cuando|quand)\b", re.I)),
    ("where", re.compile(r"^\s*(where|где|куда|откуда|wo|woher|wohin|dónde|donde|où)\b", re.I)),
    ("who", re.compile(r"^\s*(who|whom|whose|кто|кого|кому|wer|wen|wem|quién|quien|qui)\b", re.I)),
    ("why", re.compile(r"^\s*(why|почему|зачем|warum|por\s+qué|pourquoi)\b", re.I)),
    ("how_many", re.compile(r"^\s*(how\s+many|how\s+much|how\s+long|how\s+often|сколько|wieviel|cuánt[oa]s?|combien)\b", re.I)),
    ("which", re.compile(r"^\s*(which|какой|какая|какое|какие|каким|какую|какого|welche[rsnm]?|cuál|cual|quel|quelle|quels|quelles)\b", re.I)),
    ("how", re.compile(r"^\s*(how|как|wie|cómo|como|comment)\b", re.I)),
    ("what", re.compile(r"^\s*(what|что|чего|чем|was|qué|que|qu'est-ce que)\b", re.I)),
]


def qtype(q):
    """Language-agnostic question type or None. Used to pick the same search route as EN who/what/when/..."""
    s = (q or "").strip()
    if not s:
        return None
    for name, rx in _QTYPE:
        if rx.search(s):
            return name
    return None
_NAME = re.compile(r"\b([A-ZА-ЯЁ][\w'’-]+)")
_SKIPCAP = set("what when where who which why how did do does is are was were i the a an что когда где кто как почему сколько какой какая какие was wann wo wer wie warum qué cuándo dónde".split())

def _names(q):
    out = []
    for m in _NAME.finditer(q):
        w = m.group(1)
        if w.lower().strip("'’s") in _SKIPCAP or m.start() == 0 and w.lower() in _SKIPCAP:
            continue
        if m.start() == 0 or q[:m.start()].strip() in ("¿",):
            continue
        out.append(w)
    return out

def _first_person(s, names):
    for n in names:
        base = re.sub(r"['’]s$", "", n)
        s = re.sub(r"\b" + re.escape(base) + r"['’]s\b", "my", s)
        s = re.sub(r"\b" + re.escape(base) + r"\b", "I", s, count=1)
    s = re.sub(r"\bher\b|\bhis\b|\btheir\b", "my", s)
    return re.sub(r"\s+", " ", s).strip()

def is_question(q):
    q = (q or "").strip()
    return q.endswith("?") or bool(_EN_Q.match(q) or _WH_ANY.match(q) or _RU_WH.search(q[:25]) or _DE_WH.match(q) or _ES_WH.match(q))

def forms(q):
    q = (q or "").strip()
    out = []
    names = _names(q)
    m = _EN_Q.match(q)
    if m:
        rest = m.group(4)
        head = [w for w in (m.group(2) or "").split() if w.lower() not in ("of", "kind", "type", "types", "sort")]
        if head:
            rest = rest + " " + " ".join(head)
        out.append(rest)
        subj = rest.split()[0] if rest.split() else ""
        if subj[:1].isupper() and not subj.isupper():
            out.append(_first_person(rest, [subj]))
    else:
        m2 = _EN_Q2.match(q)
        s = None
        if m2 and re.match(r"^[A-Za-z]", q):
            s = m2.group(2)
        elif _WH_ANY.match(q):
            s = _WH_ANY.sub("", q).rstrip("? ")
        elif re.search(r"[а-яё]", q, re.I):
            s = re.sub(r"\s+", " ", _RU_WH.sub(" ", q)).strip(" ?")
        elif _DE_WH.match(q):
            s = _DE_WH.sub("", q).rstrip("? ")
        elif _ES_WH.match(q):
            s = _ES_WH.sub("", q).strip("¿? ")
        elif _FR_WH.match(q):
            s = _FR_WH.sub("", q).rstrip("? ")
        if s:
            out.append(s)
            subj = s.split()[0] if s.split() else ""
            if re.match(r"^[A-Za-z]", s) and subj[:1].isupper() and not subj.isupper() and subj.lower() not in ("the", "i"):
                out.append(_first_person(s, [subj]))
    seen, res = set(), []
    for f in out:
        f = f.strip()
        if f and f.lower() != q.lower() and f.lower() not in seen:
            seen.add(f.lower()); res.append(f)
    return res[:3]


# ---------------- optional server cheap-LLM (off by default: no gain on the eval) ----------------
_LLM_SYS = ("You rewrite a memory-search question into short declarative search texts. Goal: retrieval, not answering.\n"
            "Rules:\n- Do NOT answer. Never invent the missing fact. No placeholders like [date].\n"
            "- Statement form, not a question: undo question word order and do-support.\n"
            "- Keep names and specific words exactly.\n"
            "- Give 3 items, each under 12 words: third person; first person as said in chat; a paraphrase with synonyms.\n"
            "- Language: the question language, plus one English item if the question is not English.\n"
            "Output only a JSON array of strings.")


def _cache():
    c = sqlite3.connect(CACHE, timeout=5)
    c.execute("CREATE TABLE IF NOT EXISTS q2s_cache (h TEXT PRIMARY KEY, forms TEXT, t REAL)")
    return c


def llm_forms(query):
    v = cfg()
    h = hashlib.sha256(("v1|%s|%s" % (v["q2s_model"], re.sub(r"\s+", " ", query.strip().lower()))).encode()).hexdigest()[:24]
    try:
        c = _cache()
        row = c.execute("SELECT forms FROM q2s_cache WHERE h=?", (h,)).fetchone()
        c.close()
        if row:
            return json.loads(row[0])
    except Exception:
        pass
    try:
        from app import consult_pool as _P
        from app.security import polza_post
        body = {"model": v["q2s_model"], "max_tokens": 200,
                "messages": [{"role": "system", "content": _LLM_SYS}, {"role": "user", "content": query[:300]}]}
        r = _P._post(polza_post, body, float(v["q2s_timeout_s"]))
        txt = r.json()["choices"][0]["message"].get("content") or ""
        m = re.search(r"\[.*\]", txt, re.S)
        arr = sanitize(json.loads(m.group(0)) if m else [], query)
        c = _cache(); c.execute("INSERT OR REPLACE INTO q2s_cache VALUES (?,?,?)", (h, json.dumps(arr, ensure_ascii=False), time.time())); c.commit(); c.close()
        return arr
    except Exception as e:
        print("[q2s] llm skipped: %s" % type(e).__name__, flush=True)
        return []


# ---------------- GB-31: cross-language expansion ----------------
_XL_SYS = ("You expand a memory-search query for retrieval in a mixed Russian/English memory. Do NOT answer it and do not add facts.\n"
           "Return only a JSON array of 2 short strings, each under 12 words:\n"
           "1) the query translated to {target}; keep names, ids, numbers and technical terms as they are;\n"
           "2) the query in its own language, with common synonyms for its key words.")
_XL_POOL = None


def xl_enabled():
    if (os.environ.get("SKV_Q2S_XL") or "").strip().lower() in ("0", "off", "false", "no"):
        return False
    return bool(cfg().get("q2s_xl"))


def _xl_key(model, q):
    return hashlib.sha256(("xl1|%s|%s" % (model, q.lower())).encode()).hexdigest()[:24]


def xl_forms(query):
    """[translation, synonyms] for query, cached in q2s_cache. [] on timeout or error (not cached)."""
    q = re.sub(r"\s+", " ", (query or "").strip())[:300]
    if len(q) < 3 or not re.search(r"[A-Za-zА-Яа-яЁё]{3}", q):
        return []
    v = cfg()
    model = v.get("q2s_xl_model") or v["q2s_model"]
    h = _xl_key(model, q)
    try:
        c = _cache()
        row = c.execute("SELECT forms FROM q2s_cache WHERE h=?", (h,)).fetchone()
        c.close()
        if row:
            return json.loads(row[0])
    except Exception:
        pass
    cyr = len(re.findall(r"[А-Яа-яЁё]", q)); lat = len(re.findall(r"[A-Za-z]", q))
    target = "English" if cyr >= lat else "Russian"
    try:
        from app import consult_pool as _P
        from app.security import polza_post
        body = {"model": model, "max_tokens": 120, "temperature": 0,
                "messages": [{"role": "system", "content": _XL_SYS.format(target=target)}, {"role": "user", "content": q}]}
        r = _P._post(polza_post, body, float(v.get("q2s_xl_timeout_s") or 1.2))
        txt = r.json()["choices"][0]["message"].get("content") or ""
        m = re.search(r"\[.*\]", txt, re.S)
        arr = sanitize(json.loads(m.group(0)) if m else [], q)[:2]
        c = _cache(); c.execute("INSERT OR REPLACE INTO q2s_cache VALUES (?,?,?)", (h, json.dumps(arr, ensure_ascii=False), time.time())); c.commit(); c.close()
        STATS["xl"] = STATS.get("xl", 0) + 1
        return arr
    except Exception as e:
        print("[q2s] xl skipped: %s" % type(e).__name__, flush=True)
        return []


def _xl_submit(query):
    """Start the expansion next to the raw search; None when off."""
    global _XL_POOL
    if not xl_enabled() or not (query or "").strip():
        return None
    try:
        if _XL_POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _XL_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="q2s_xl")
        return _XL_POOL.submit(xl_forms, query)
    except Exception:
        return None


def _xl_collect(fut, timeout):
    if fut is None:
        return []
    try:
        return list(fut.result(timeout=timeout) or [])
    except Exception:
        return []


# ---------------- search ----------------
def _fuse(lists, top_k, k=60, mode="sum"):
    """Weighted RRF. lists = [(weight, [(eid, score)], family)] or a 4th item, that list's RRF k.
    mode "max" = max over the forms of one family, then sum across families."""
    fam = {}
    for item in lists:
        w, lst, f = item[0], item[1], item[2]
        lk = item[3] if len(item) > 3 and item[3] else k
        d = fam.setdefault(f if mode == "max" else id(lst), {})
        for r, (e, _s) in enumerate(lst or []):
            v = w / (float(lk) + r + 1)
            d[e] = max(d.get(e, 0.0), v) if mode == "max" else d.get(e, 0.0) + v
    sc = {}
    for d in fam.values():
        for e, v in d.items():
            sc[e] = sc.get(e, 0.0) + v
    return sorted(sc.items(), key=lambda x: -x[1])[:top_k]


def _context_lines(context):
    """Up to three context strings. An explicit empty list does not fall through to the context var."""
    if context is None:
        context = CONTEXT.get()
    if not context:
        return []
    if isinstance(context, str):
        context = [context]
    if not isinstance(context, (list, tuple)):
        return []
    out = []
    seen = set()
    for x in context:
        t = re.sub(r"\s+", " ", str(x or "")).strip()[:400]
        key = t.lower()
        if len(t) >= 3 and key not in seen:
            seen.add(key)
            out.append(t)
        if len(out) >= 3:
            break
    return out


def _context_weight(v):
    try:
        w = float(v.get("q2s_w_context", 0.25))
    except Exception:
        w = 0.25
    if w < 0.2:
        w = 0.2
    if w > 0.3:
        w = 0.3
    return w


_CTX_TOKEN = re.compile(
    r"(?:remember_\d+|profile_[0-9a-f]{6,}|\bT\d{2,3}\b|"
    r"[\w.-]+\.(?:py|md|txt|html|json|docx|sh)|/[\w./-]{3,})",
    re.I,
)


def _context_ranked(uid, lines, pool):
    """Fuse the one or two previous replies. A filename or id is a word hit first.

    Hybrid's vector half was burying the file the previous line names. The word list
    stays at weight 1 and the vector list at 0.35, so the rare token leads.
    """
    from app import search_v2 as _v2
    parts = []
    for i, line in enumerate(lines[:3]):
        try:
            words, _rare = _v2.fts_ranked(uid, line, limit=pool)
        except Exception as e:
            print("[q2s] context words skipped: %s" % type(e).__name__, flush=True)
            words = []
        try:
            hy = _v2.hybrid(uid, line, top_k=pool)[0]
        except Exception as e:
            print("[q2s] context skipped: %s" % type(e).__name__, flush=True)
            hy = []
        if words:
            parts.append((1.0, words, "ctxw%d" % i))
        if hy:
            parts.append((0.35, hy, "ctxv%d" % i))
    if not parts:
        return []
    return _fuse(parts, pool, mode="sum")


def _attach_context(primary, ctx, weight=0.25, strong=False):
    """Add the context ranking to the fused question.

    A fixed RRF weight of 0.25 never reaches the few centres the pack keeps, because
    the question and its rule form are already summed. When the previous line names a
    file or an id, the first three context hits sit just above that fused top so the
    file is packed. Otherwise rank-1 stays under the best question hit.
    """
    if not ctx:
        return list(primary or [])
    primary = list(primary or [])
    top = primary[0][1] if primary else 0.0
    if top <= 0:
        top = 1.0 / 61.0
    shelf = min(0.97, 0.92 * (float(weight) / 0.25))
    lead = (1.15, 1.08, 1.02) if strong else ()
    sc = {e: s for e, s in primary}
    for r, (e, _s) in enumerate(ctx):
        if r < len(lead):
            add = top * lead[r]
        else:
            add = (top * shelf) / (1 + r)
        sc[e] = sc.get(e, 0.0) + add
    return sorted(sc.items(), key=lambda kv: -kv[1])


def plan(query, search_as=None):
    """-> (kind, forms) ; kind in agent|rules|llm|None (None = use the normal path)."""
    v = cfg()
    agent = sanitize(search_as, query)
    if agent:
        return "agent", agent
    if not is_question(query):
        return None, []
    fs = forms(query) if v.get("q2s_rules", True) else []
    if v.get("q2s_llm"):
        lf = llm_forms(query)
        if lf:
            return "llm", fs + lf
    return "rules", fs   # a question with no rule forms still gets raw hybrid (not the name_and_meaning route)


def _hybrid_pair(uid, query, pool):
    """2026-11-02 DIAG (flag q2s_forms_nf): one vector + one keyword search, fused twice: with the name boost of
    search_v2.hybrid (x5 cosine for turns that contain a capitalized query word) and without it. LoCoMo turns rarely
    carry the asked name (the speaker is never written), so on rule forms the boost pushed 37 of 63 named golds down
    (e.g. L10 "How long has Caroline had her current group of friends": rank 6 -> 77). Falls back to hybrid() twice."""
    from app import search_v2 as _v2, semantic as _sem
    c = _v2.cfg()
    nfil = getattr(_v2, "name_filter", None)
    if c.get("chunks") or nfil is None:
        r = _v2.hybrid(uid, query, top_k=pool)[0]
        return r, r
    sem = []
    try:
        from app import search_line as _ln
        sem, _v = _ln.semantic_visible(uid, query, k=100)
    except Exception as e:
        print("[q2s] semantic skipped: %s" % type(e).__name__, flush=True)
    words, rare = _v2.fts_ranked(uid, query, limit=max(c["fts_limit"], 80))
    try:
        _v2.note_signals(query, sem, words, rare)
    except Exception:
        pass
    ww = _v2.word_weight(c, rare)
    out = []
    for s in (nfil(uid, sem, query), sem):
        fused = _v2.wrrf(s, words, c["w_vec"], ww)
        fused = _v2._impute_pending(uid, fused, s, words, c["w_vec"])
        out.append(fused[:pool])
    return out[0], out[1]


def search(uid, query, top_k=20, search_as=None, context=None):
    """Fused [(event_id, score)] or None when Q2S does not apply and there is no context list.

    context is the last 1-2 user replies (weight q2s_w_context, default 0.25). It is its own
    list. It is not concatenated onto query and it is not search_as.
    """
    from app import search_v2 as _v2
    v = cfg()
    lines = _context_lines(context)
    kind, fs = plan(query, search_as)
    xl_fut = _xl_submit(query)
    if not kind and not lines and xl_fut is None:
        STATS["skip"] += 1
        return None
    pool = max(60, top_k)
    q = (query or "").strip()[:500]
    raw = []
    if q:
        raw, _ = _v2.hybrid(uid, q, top_k=pool)
    xl = _xl_collect(xl_fut, float(v.get("q2s_xl_timeout_s") or 1.2) + 0.3)
    if not kind and not lines and not xl:
        STATS["skip"] += 1
        return None
    if not kind and xl and not lines:
        kind, fs = "xl", []
    if kind == "xl":
        lists = [(v.get("q2s_w_raw", 1.0), raw, "raw")]
        mode = "sum"
    elif kind:
        w_raw = v["q2s_w_raw_agent"] if kind == "agent" else v["q2s_w_raw"]
        w_f = {"agent": v["q2s_w_agent"], "rules": v["q2s_w_rules"], "llm": v["q2s_w_llm"]}[kind]
        lists = [(w_raw, raw, "raw")]
        nf = v.get("q2s_forms_nf") if kind == "rules" else None   # 2026-11-02 DIAG: share of the no-name-boost hybrid per rule form
        for f in fs:
            try:
                if nf:
                    boosted, plain = _hybrid_pair(uid, f, pool)
                    b = min(max(float(nf), 0.0), 1.0)
                    lists.append((w_f * (1 - b), boosted, "rules_nb%d" % len(lists)))
                    lists.append((w_f * b, plain, "rules_np%d" % len(lists)))
                else:
                    lists.append((w_f, _v2.hybrid(uid, f, top_k=pool)[0], kind))
            except Exception as e:
                print("[q2s] form skipped: %s" % type(e).__name__, flush=True)
        mode = v.get("q2s_fuse_agent", "max") if kind == "agent" else v.get("q2s_fuse_rules", "sum")
    else:
        lists = [(v.get("q2s_w_raw", 1.0), raw, "raw")]
        mode = "sum"
        kind = "context"
    if xl:
        xls = []
        for f in xl:
            try:
                xls.append((1.0, _v2.hybrid(uid, f, top_k=pool)[0], "xl"))
            except Exception as e:
                print("[q2s] xl form skipped: %s" % type(e).__name__, flush=True)
        if xls:
            lists.append((float(v.get("q2s_w_xl", 0.6)), _fuse(xls, pool, mode="max"), "xl"))
    ranked = _context_ranked(uid, lines, pool) if lines else []
    STATS[kind] = STATS.get(kind, 0) + 1
    res = _fuse(lists, pool, mode=mode)
    strong = any(_CTX_TOKEN.search(line) for line in lines)
    res = _attach_context(res, ranked, _context_weight(v), strong=strong)
    if v.get("q2s_pron") and is_question(query):   # 2026-11-02 Q2S-PRON: names exact + short pronoun form by meaning inside them
        try:
            from app import q2s_pron as _pr
            return _pr.insert(res, _pr.lists(uid, query, v), v)[:top_k]
        except Exception as e:
            print("[q2s] pron skipped: %s" % type(e).__name__, flush=True)
    return res[:top_k]


def text_core(uid, query, top_k=20, since=None, until=None, exclude_imports=False, source=None):
    """search_text.text_search entry: Q2S when on and applicable, else the unchanged _text_search_core; then passage rerank of the top."""
    out = _text_core0(uid, query, top_k, since, until, exclude_imports, source)
    # A short follow-up's file lives in the context list, not in the question.
    # Passage rerank scores overlap with the question only and pushes that file out of the pack.
    if _context_lines(None):
        return out
    try:
        from app import passage_rr as _prr
        return _prr.rerank(uid, query, out, cfg())
    except Exception as e:
        print("[q2s] passage_rr skipped: %s" % type(e).__name__, flush=True)
        return out


def _text_core0(uid, query, top_k=20, since=None, until=None, exclude_imports=False, source=None):
    from app import search_text as _st, search_v2 as _v2
    if enabled() and _v2.enabled() and not (since or until or exclude_imports or (source and source.lower() != "events")):
        try:
            fused = search(uid, query, top_k, SEARCH_AS.get())
            if fused:
                out = _st._arch(uid, query, _st._out(uid, fused))
                if out:
                    return out
        except Exception as e:
            STATS["err"] += 1
            print("[q2s] fallback to normal search: %s" % type(e).__name__, flush=True)
    return _st._text_search_core(uid, query, top_k, since, until, exclude_imports, source)
