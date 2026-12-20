"""Search v2 (2026-10-20): stopwords + light Russian/English stemming in a separate FTS5 table
(events_fts_stem, old events_fts untouched), weighted RRF (vector 1.0 / words 0.5, full word weight for
rare terms), and grouping of hits by parent L1/L2 summaries with drill-down (parent_id).
Switch: /data/skv/search_config.json {"search_v2": true}. Missing file or false = old behaviour."""
import json, os, re, sqlite3, zlib

CFG_PATH = "/data/skv/search_config.json"
DEF = {"search_v2": False, "vec_k": 50, "w_vec": 1.0, "w_words": 0.5, "w_words_rare": 1.0, "w_words_latin": 2.0,
       "rare_df": 0.02, "min_cos": 0.40, "weak_cos": 0.50, "common_df": 0.25, "fts_limit": 30}


def cfg():
    c = dict(DEF)
    try:
        with open(CFG_PATH) as f:
            c.update(json.load(f))
    except Exception:
        pass
    return c


def enabled():
    return bool(cfg().get("search_v2"))


STOP = set("""и в во не что он на я с со как а то все всё она так его но да ты к у же вы за бы по только ее её мне было вот от
меня еще ещё нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять уж вам ведь там потом
себя ничего ей может они тут где есть надо ней для мы тебя их чем была сам чтоб без будто чего раз тоже себе под будет ж тогда
кто этот того потому этого какой совсем ним здесь этом один почти мой тем чтобы нее неё сейчас были куда зачем всех никогда можно
при наконец два об другой хоть после над больше тот через эти нас про всего них какая много разве три эту моя впрочем хорошо
свою этой перед иногда лучше чуть том нельзя такой им более всегда конечно всю между это эта какие какое каким какую такое такие
такая также тоже который которые которая которое что-то как-то почему зачем сколько обсуждали обсуждаем говорили расскажи скажи
объясни помнишь знаешь давай нам наш наша наши ваш нашей был была были было вообще просто очень значит ещё ещё
the a an and or of to in on at for with is are was were be been it this that these those what which who how why when where
do does did can could would should will about from by as not no yes you we they he she i me my our your their there here""".split())
STOP_TITLE = set("делай делаем сделай давай дальше друг хорошо понял поняла поясни просто ладно смотри слушай нужно надо думаю кажется получается тоесть значит вообще сейчас потом снова опять next".split())

_TOK = re.compile(r"\w+", re.UNICODE)
_V = set("аеиоуыэюяё")
_PG = re.compile(r"((ив|ивши|ившись|ыв|ывши|ывшись)|((?<=[ая])(в|вши|вшись)))$")
_REFL = re.compile(r"(с[яь])$")
_ADJ = re.compile(r"(ее|ие|ые|ое|ими|ыми|ей|ий|ый|ой|ем|им|ым|ом|его|ого|ему|ому|их|ых|ую|юю|ая|яя|ою|ею)$")
_PART = re.compile(r"((ивш|ывш|ующ)|((?<=[ая])(ем|нн|вш|ющ|щ)))$")
_VERB = re.compile(r"((ила|ыла|ена|ейте|уйте|ите|или|ыли|ей|уй|ил|ыл|им|ым|ен|ило|ыло|ено|ят|ует|уют|ит|ыт|ены|ить|ыть|ишь|ую|ю)|((?<=[ая])(ла|на|ете|йте|ли|й|л|ем|н|ло|но|ет|ют|ны|ть|ешь|нно)))$")
_NOUN = re.compile(r"(а|ев|ов|ие|ье|е|иями|ями|ами|еи|ии|и|ией|ей|ой|ий|й|иям|ям|ием|ем|ам|ом|о|у|ах|иях|ях|ы|ь|ию|ью|ю|ия|ья|я)$")
_SUPER = re.compile(r"(ейш|ейше)$")
_DER = re.compile(r"(ост|ость)$")
_EN = re.compile(r"(ies|ing|ed|es|s)$")


def stem_ru(w):
    """Compact Snowball-style Russian stemmer (RV region; derivational step simplified)."""
    w = w.replace("ё", "е")
    i = next((k for k, ch in enumerate(w) if ch in _V), None)
    if i is None:
        return w
    pre, rv = w[:i + 1], w[i + 1:]
    m = _PG.search(rv)
    if m:
        rv = rv[:m.start()]
    else:
        rv = _REFL.sub("", rv)
        m = _ADJ.search(rv)
        if m:
            rv = rv[:m.start()]
            m2 = _PART.search(rv)
            if m2:
                rv = rv[:m2.start()]
        else:
            m = _VERB.search(rv)
            if m:
                rv = rv[:m.start()]
            else:
                rv = _NOUN.sub("", rv)
    rv = re.sub(r"и$", "", rv)
    if len(rv) > 4:
        rv = _DER.sub("", rv)
    if rv.endswith("нн"):
        rv = rv[:-1]
    else:
        rv = _SUPER.sub("", rv)
        rv = re.sub(r"ь$", "", rv)
    out = pre + rv
    return out if len(out) >= 2 else w


def stem(tok):
    t = tok.lower()
    if re.search(r"[а-яё]", t):
        return stem_ru(t)
    if "_" in t or any(ch.isdigit() for ch in t) or len(t) <= 4:
        return t
    return _EN.sub("", t) if len(t) > 5 else t


def tokens(text):
    return [t for t in _TOK.findall(text or "")]


def stem_text(text):
    return " ".join(stem(t) for t in tokens(text))


def query_terms(q):
    """[(original, stem, is_latin_term)] without stopwords/short words, unique by stem."""
    out, seen = [], set()
    for t in tokens(q):
        lo = t.lower()
        if lo in STOP or (len(lo) < 3 and not any(ch.isdigit() for ch in lo)):
            continue
        s = stem(t)
        if s in seen:
            continue
        seen.add(s)
        latin = bool(re.fullmatch(r"[A-Za-z0-9_]+", t)) and ("_" in t or t.isupper() or any(c.isdigit() for c in t) or t[:1].isupper())
        out.append((t, s, latin))
    return out


def _db(uid):
    from app.semantic import BASE_DIR, account_name
    return os.path.join(BASE_DIR, account_name(uid) + ".db")


def sync(conn):
    """Lazily add new events to events_fts_stem (rowid watermark). Old events_fts is not touched."""
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS events_fts_stem USING fts5(event_id UNINDEXED, body, tokenize=\"unicode61 tokenchars '_'\")")
    conn.execute("CREATE TABLE IF NOT EXISTS events_fts_stem_state (k TEXT PRIMARY KEY, v INTEGER)")
    row = conn.execute("SELECT v FROM events_fts_stem_state WHERE k='rowid'").fetchone()
    last = row[0] if row else 0
    try:
        rows = conn.execute(
            "SELECT rowid, event_id, raw_dialogue, coalesce(essence,'') FROM event_metadata WHERE rowid > ? ORDER BY rowid",
            (last,),
        ).fetchall()
        wide = True
    except sqlite3.OperationalError:
        rows = conn.execute(
            "SELECT rowid, event_id, raw_dialogue FROM event_metadata WHERE rowid > ? ORDER BY rowid",
            (last,),
        ).fetchall()
        wide = False
    rows_all = rows
    fresh = [r for r in rows if not (r[2] or "").startswith("[archived]")]
    have = set()
    eids = [r[1] for r in fresh if r[1]]
    if eids:
        try:
            marks = ",".join("?" * len(eids))
            have = {r[0] for r in conn.execute(
                "SELECT event_id FROM events_fts_stem WHERE event_id IN (%s)" % marks, eids
            )}
        except sqlite3.Error:
            have = set()
    rows = [r for r in fresh if r[1] not in have]
    if rows:
        def _body(r):
            raw = r[2] or ""
            try:
                from app.ctx_v2 import index_text
                raw = index_text(raw)
            except Exception:
                pass
            if not wide:
                return stem_text(raw)
            try:
                from app.gloss_note import fts_body
                return stem_text(fts_body(r[3], raw))
            except Exception:
                return stem_text(raw)
        conn.executemany("INSERT INTO events_fts_stem(event_id, body) VALUES (?,?)",
                         [(r[1], _body(r)) for r in rows])
    if rows_all:
        conn.execute("INSERT OR REPLACE INTO events_fts_stem_state VALUES ('rowid', ?)", (rows_all[-1][0],))
        conn.commit()


def _qa_split(raw):
    m = re.match(r"\s*Q:\s*(.*?)\n\s*A:\s*(.*)$", raw or "", re.S)
    return (m.group(1), m.group(2)) if m else ((raw or ""), "")


def _qa_on(conn):
    """GB-33 core (SKV_CORE_FTSQA=1): Q / A stems in two columns, bm25 weights 1.5 / 1.0. Table events_fts_qa is
    created by build_fts_qa() (offline) and kept in step by sync_qa(); remove = DROP TABLE events_fts_qa(_state)."""
    if (os.environ.get("SKV_CORE_FTSQA") or "").strip().lower() not in ("1", "on", "true", "yes"):
        return False
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='events_fts_qa'").fetchone():
            return False
        sync_qa(conn)
        return True
    except Exception:
        return False


def sync_qa(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS events_fts_qa_state (k TEXT PRIMARY KEY, v INTEGER)")
    row = conn.execute("SELECT v FROM events_fts_qa_state WHERE k='rowid'").fetchone()
    last = row[0] if row else 0
    rows = conn.execute("SELECT rowid, event_id, raw_dialogue FROM event_metadata WHERE rowid > ? ORDER BY rowid", (last,)).fetchall()
    if not rows:
        return
    fresh = [r for r in rows if r[1] and not (r[2] or "").startswith("[archived]")]
    conn.executemany("INSERT INTO events_fts_qa(event_id, q, a) VALUES (?,?,?)",
                     [(r[1],) + tuple(stem_text(x) for x in _qa_split(r[2])) for r in fresh])
    conn.execute("INSERT OR REPLACE INTO events_fts_qa_state VALUES ('rowid', ?)", (rows[-1][0],))
    conn.commit()


def build_fts_qa(db_path):
    """Offline, on a copy first. Adds a NEW table; the old events_fts_stem is untouched."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS events_fts_qa USING fts5(event_id UNINDEXED, q, a, tokenize=\"unicode61 tokenchars '_'\")")
        sync_qa(conn)
        return conn.execute("SELECT count(*) FROM events_fts_qa").fetchone()[0]
    finally:
        conn.close()


def fts_ranked(uid, query, limit=30):
    """Return (ranked [(eid, score)], rare: bool). Uses informative stems only."""
    c = cfg()
    terms = query_terms(query)
    if not terms:
        return [], False
    try:
        conn = sqlite3.connect(_db(uid), timeout=10)
    except Exception:
        return [], False
    try:
        sync(conn)
        n = conn.execute("SELECT count(*) FROM events_fts_stem").fetchone()[0] or 1
        scored = []
        for t, s, latin in terms:
            df = conn.execute("SELECT count(*) FROM events_fts_stem WHERE events_fts_stem MATCH ?", ('"' + s.replace('"', '') + '"',)).fetchone()[0]
            scored.append((t, s, latin, df))
        use = [x for x in scored if x[3] > 0 and x[3] / n <= c["common_df"]]
        if not use:
            nz = [x for x in scored if x[3] > 0]
            use = sorted(nz, key=lambda x: x[3])[:1]
        if not use:
            return [], False
        rare_terms = [x for x in use if x[2] or x[3] / n <= c["rare_df"]]
        rare = 2 if any(x[2] for x in use) else (1 if (rare_terms or len(use) <= 2) else 0)
        if rare_terms:
            use = rare_terms   # rare/latin terms decide alone, common words would drown them in bm25
        expr = " OR ".join('"' + x[1].replace('"', '') + '"' for x in use[:12])
        from app import search_line as _ln
        line_sql = _ln.attach_vis(conn)
        if _qa_on(conn):
            rows = conn.execute("SELECT event_id, bm25(events_fts_qa, 0.0, 1.5, 1.0) FROM events_fts_qa WHERE events_fts_qa MATCH ? "
                                "AND event_id IN (SELECT event_id FROM event_metadata) %s ORDER BY bm25(events_fts_qa, 0.0, 1.5, 1.0) LIMIT ?" % line_sql,
                                (expr, limit)).fetchall()
        else:
            rows = conn.execute("SELECT event_id, bm25(events_fts_stem) FROM events_fts_stem WHERE events_fts_stem MATCH ? "
                                "AND event_id IN (SELECT event_id FROM event_metadata) %s ORDER BY bm25(events_fts_stem) LIMIT ?" % line_sql,
                                (expr, limit)).fetchall()
    except Exception as e:
        print(f"[search_v2] fts failed: {e}", flush=True)
        return [], False
    finally:
        conn.close()
    out, seen = [], set()
    for eid, sc in rows:
        if eid not in seen:
            seen.add(eid)
            out.append((eid, float(-sc)))
    return out, rare




QUESTION_STARTS = ["when did", "what did", "what is", "what are", "where did", "how long", "what types of", "what do", "what kind of", "who did", "who is", "who are"]
_QSTRIP = re.compile(
    r"^\s*(when did|what did|what is|what are|where did|how long|what types of|what do|what kind of|"
    r"who did|who is|who are|when|what|where|who|how|which|why|"
    r"когда|что|где|кто|как|почему|зачем|сколько|какой|какая|какое|какие|"
    r"wann|was|wo|wer|wie|warum|qué|cuando|dónde|quién|cómo|quand|où|qui|comment)\b[\s,.:;?¿¡]*",
    re.I)

def reformulate(query):
    q = query.strip().rstrip("?").strip()
    ql = q.lower()
    # extract capitalized names
    names = []
    skip = ("what", "when", "where", "who", "how", "the", "did", "does", "is", "are",
            "что", "когда", "где", "кто", "как", "почему", "сколько", "какой", "какая")
    for tok in q.split():
        if tok[:1].isupper() and len(tok) > 2 and tok.lower() not in skip:
            names.append(tok)
    name = names[0] if names else None
    # strip question words (EN phrases first, then per-language table)
    narrative = q
    for w in QUESTION_STARTS:
        if ql.startswith(w):
            narrative = q[len(w):].strip()
            break
    else:
        narrative = _QSTRIP.sub("", q).strip() or q
    # remove name from narrative (name is exact, rest is vector)
    if name:
        narrative = narrative.replace(name, "").replace(name.lower(), "").strip()
    return name, narrative

def anchors(query):
    """Capitalized names in the query (Melanie, Caroline)."""
    out=[]
    for t in tokens(query):
        if t[:1].isupper() and len(t)>2 and t.lower() not in STOP:
            out.append(t.lower())
    return out

# Cosine similarity, applied to the vector list before RRF. Not a cut on the fused score.
COS_BEFORE_FUSION = 0.35

# GB-29: per-request topic signals for the turn pack. The /search route sets a dict; each
# hybrid() run on the query or a search_as form records the best cosine per event and the
# keyword hits of an exact (latin / digit) term. Runs on context lines are not recorded.
import contextvars as _cv
SIGNALS = _cv.ContextVar("skv_search_signals", default=None)


def _sid_of(eid):
    return str(eid or "").split("::")[-1]


def _is_context_query(query):
    try:
        from app import q2s as _q
        lines = _q.CONTEXT.get() or []
    except Exception:
        return False
    if isinstance(lines, str):
        lines = [lines]
    q = re.sub(r"\s+", " ", str(query or "")).strip()[:300]
    if not q:
        return False
    for line in lines or []:
        t = re.sub(r"\s+", " ", str(line or "")).strip()
        if t and (t[:300] == q or (len(q) > 20 and q in t)):
            return True
    return False


def note_signals(query, sem, words, rare):
    d = SIGNALS.get()
    if d is None or _is_context_query(query):
        return
    try:
        for eid, score in sem or []:
            k = _sid_of(eid)
            c = d.setdefault(k, {})
            c["cos"] = max(float(c.get("cos") or 0.0), float(score))
        if rare == 2:
            for eid, _s in list(words or [])[:10]:
                d.setdefault(_sid_of(eid), {})["rare"] = True
    except Exception:
        return


def annotate(results):
    """Copy the recorded cosine / exact-term signals onto /search result dicts. Never raises."""
    d = SIGNALS.get()
    if not d or not isinstance(results, list):
        return results
    for r in results:
        if not isinstance(r, dict):
            continue
        sig = d.get(_sid_of(r.get("event_id") or r.get("id")))
        if not sig:
            continue
        if sig.get("cos") is not None:
            r["cos"] = round(float(sig["cos"]), 4)
        if sig.get("rare"):
            r["rare"] = True
    return results


def cosine_keep(sem, floor=COS_BEFORE_FUSION):
    """Keep vector hits whose cosine is at least the floor. Keyword hits are a separate list."""
    kept = []
    for item in sem or []:
        try:
            eid, score = item[0], float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if score >= float(floor):
            kept.append((eid, score))
    return kept


# GB-33 core: a caller (tier-1 assembler) may set {"w_fts", "w_vec"} for one hybrid() call under SKV_CORE_RRF2.
WEIGHTS = _cv.ContextVar("skv_core_weights", default=None)


def wrrf(vec, words, w_vec, w_words, k=60):
    fused = {}
    for w, lst in ((w_vec, vec), (w_words, words)):
        for r, (eid, _s) in enumerate(lst):
            fused[eid] = fused.get(eid, 0.0) + w / (k + r + 1)
    return sorted(fused.items(), key=lambda x: -x[1])



def name_filter(uid, sem, query, factor=5.0):
    """Turns naming the person rise. Among them, turns with the content words rise more."""
    names=anchors(query)
    if not names or not sem:
        return sem
    content=[t.lower() for t in tokens(query) if len(t)>3 and t.lower() not in names and t.lower() not in STOP]
    try:
        conn=sqlite3.connect(_db(uid), timeout=10)
        ids=[e for e,_ in sem]
        qmarks=",".join("?"*len(ids))
        rows=conn.execute("SELECT event_id, raw_dialogue FROM event_metadata WHERE event_id IN (%s)"%qmarks, ids).fetchall()
        conn.close()
    except Exception:
        return sem
    text={e:(r or "").lower() for e,r in rows}
    out=[]
    for e,s in sem:
        body=text.get(e,"")
        if any(n in body for n in names):
            s=s*factor
            if content and any(w in body for w in content):
                s=s*1.5
        out.append((e,s))
    out.sort(key=lambda x:-x[1])
    return out


def words_then_meaning(uid, query, top_k=20):
    """Keyword pool first, then re-rank by meaning inside it."""
    from app import semantic as _sem
    words, _ = fts_ranked(uid, query, limit=50)
    if not words:
        return [], False
    try:
        vec=_sem.embed([query])
        hits=_sem.semantic_events(uid, query, k=100)
        vscore={e:s for e,s in hits[0]}
    except Exception:
        return words[:top_k], True
    pool=[(e, vscore.get(e, 0.0)) for e,_ in words]
    pool.sort(key=lambda x:-x[1])
    return pool[:top_k], True



def name_and_meaning(uid, query, top_k=20):
    """Name by exact search. Concept by vector search. Turns with both rise."""
    from app import semantic as _sem
    name, narrative = reformulate(query)
    names=[name.lower()] if name else anchors(query)
    if not names:
        return hybrid(uid, query, top_k)
    try:
        conn=sqlite3.connect(_db(uid), timeout=10)
        name_hits=set()
        for n in names:
            rows=conn.execute("SELECT event_id FROM events_fts_stem WHERE events_fts_stem MATCH ?", (chr(34)+stem(n)+chr(34),)).fetchall()
            name_hits.update(r[0] for r in rows)
        conn.close()
    except Exception:
        return hybrid(uid, query, top_k)
    if not name_hits:
        return hybrid(uid, query, top_k)
    try:
        from app import search_line as _ln
        sem,_=_ln.semantic_visible(uid, narrative if name else query, k=100)
        # also keyword search within name hits
        kw, _ = fts_ranked(uid, narrative if name else query, limit=80)
        kw = [(e,s) for e,s in kw if e in name_hits]
        # merge: keyword hits get boost
        kw_ids = {e for e,_ in kw}
        sem = [(e, s+1.0 if e in kw_ids else s) for e,s in sem]
        sem=[(e,s) for e,s in sem if e in name_hits]
        sem = _ln.take(sem)
    except Exception:
        return hybrid(uid, query, top_k)
    sem.sort(key=lambda x:-x[1])
    return sem[:top_k], True

def hybrid(uid, query, top_k=20, vec_k=None, with_cos=False):
    """Weighted RRF of vector (mml12) and stemmed keyword search. Returns [(eid, score)].
    Line scope is applied inside retrieval (vector over-fetch + FTS line condition), not after top-k."""
    from app import semantic as _sem
    from app import search_line as _ln
    c = cfg()
    sem = []
    vk = vec_k or max(c.get("vec_k") or 50, 80, top_k)
    fk = max(c.get("fts_limit") or 30, 80, top_k)
    rrf2 = (os.environ.get("SKV_CORE_RRF2") or "").strip().lower() in ("1", "on", "true", "yes")
    if rrf2:   # GB-33 core: pools 40 + 40, words 1.2 / vector 1.0 (latin/digit term boost kept unless SKV_CORE_RRF2_LATIN=0)
        vk = fk = 40
    try:
        if c.get("chunks"):
            sem, _v = chunk_events(uid, query, k=vk)
            sem = _ln.take(sem, vk)
        else:
            sem, _v = _ln.semantic_visible(uid, query, k=vk)
    except Exception as e:
        print(f"[search_v2] semantic skipped: {e}", flush=True)
    raw_sem = sem
    sem = cosine_keep(sem)
    sem = name_filter(uid, sem, query)
    words, rare = fts_ranked(uid, query, limit=fk)
    note_signals(query, raw_sem, words, rare)
    try:
        if (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.signal_log import note_retrieval
            note_retrieval(sem, words)
    except Exception:
        pass
    if rrf2:
        cw = WEIGHTS.get() or {}
        ww = float(cw.get("w_fts") or os.environ.get("SKV_CORE_RRF2_WW") or 1.25)
        wv = float(cw.get("w_vec") or 1.0)
        if rare == 2 and not cw:
            ww = max(ww, float(os.environ.get("SKV_CORE_RRF2_RARE") or 1.6))
        fused = wrrf(sem[:40], words[:40], wv, ww)
        both = {e for e, _ in sem[:40]} & {e for e, _ in words[:40]}
        if both:
            fused = sorted(((e, s + 0.005 if e in both else s) for e, s in fused), key=lambda x: -x[1])
    else:
        fused = wrrf(sem, words, c["w_vec"], word_weight(c, rare))
    if not c.get("chunks"):
        fused = _impute_pending(uid, fused, sem, words, c["w_vec"])
    fused = _ln.take(fused, top_k)
    if with_cos:
        return fused, rare, (sem[0][1] if sem else 0.0), bool(words)
    return fused, rare


def _impute_pending(uid, fused, sem, words, w_vec, k=60):
    """Fresh turns wait for the lazy vectorizer (idle_s, ~10 min) and have no vector yet, so in RRF they
    lose the whole vector half and sink under older, vectorized events (2026-11-01: a codeword saved 2 min
    earlier was not returned). For a word hit with NO vector at all, use its word rank as its vector rank."""
    if not words:
        return fused
    have = {e for e, _s in sem}
    cand = [e for e, _s in words if e not in have]
    if not cand:
        return fused
    try:
        from app import semantic as _sem
        table = _sem.MODELS[_sem.active_tag()]["table"]
        conn = sqlite3.connect(_db(uid), timeout=10)
        try:
            q = ",".join("?" * len(cand))
            vec = {r[0] for r in conn.execute(f"SELECT event_id FROM {table} WHERE event_id IN ({q})", cand)}
        finally:
            conn.close()
    except Exception as e:
        print(f"[search_v2] impute skipped: {e}", flush=True)
        return fused
    rank = {e: r for r, (e, _s) in enumerate(words)}
    d = dict(fused)
    for e in cand:
        if e not in vec:
            d[e] = d.get(e, 0.0) + w_vec / (k + rank[e] + 1)
    return sorted(d.items(), key=lambda x: -x[1])


def word_weight(c, rare):
    return c["w_words_latin"] if rare == 2 else (c["w_words_rare"] if rare else c["w_words"])


# ---------------- grouped (L1/L2) ----------------
_DATE = re.compile(r"\b(\d{1,2}[./]\d{1,2}([./]\d{2,4})?|\d{4}-\d{2}-\d{2})\b")


def is_exact(q):
    if _DATE.search(q or ""):
        return True
    terms = query_terms(q)
    return bool(terms) and all(x[2] for x in terms)


# memory_search summary window around the matched term.
SEARCH_SNIPPET_CHARS = 380


def _snippet(raw, q, chars=None):
    if chars is None:
        chars = SEARCH_SNIPPET_CHARS
    from app.recall_polish import clean
    t = clean(raw or "")
    stems = {s for _, s, _ in query_terms(q)}
    pos = 0
    for m in _TOK.finditer(t):
        if stem(m.group(0)) in stems:
            pos = max(0, m.start() - 60)
            break
    s = t[pos:pos + chars].replace("\n", " ")
    return ("…" if pos else "") + s + ("…" if pos + chars < len(t) else "")


def grouped(uid, query, top_k=8, parent_id=None, hits_per_group=3):
    conn = sqlite3.connect(_db(uid), timeout=10)
    try:
        l1 = conn.execute("SELECT session_id, topic, summary_text, created_at, from_rowid, to_rowid FROM summary_l1 "
                          "WHERE from_rowid IS NOT NULL").fetchall()
        l2 = conn.execute("SELECT id, period_key, period_from, period_to, from_rowid, to_rowid, substr(text,1,300) FROM summary_l2_blocks "
                          "WHERE from_rowid IS NOT NULL").fetchall()
        v2t = {}
        if cfg().get("l1_v2"):
            try:
                v2t = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT session_id, title, summary FROM summary_l1_v2")}
            except Exception:
                v2t = {}
        rng = None
        if parent_id:
            p = [x for x in l1 if x[0] == parent_id]
            if p:
                rng = (p[0][4], p[0][5])
            else:
                p = [x for x in l2 if str(x[0]) == str(parent_id) or x[1] == parent_id]
                if p:
                    rng = (p[0][4], p[0][5])
            if not rng:
                return {"mode": "grouped", "groups": [], "results": [], "note": "parent_id not found"}
        if rng:   # drill-down: filter both branches to the parent's range BEFORE fusion
            from app import semantic as _sem
            c = cfg()
            inr = {e for (e,) in conn.execute("SELECT event_id FROM event_metadata WHERE rowid BETWEEN ? AND ?", rng)}
            sem = _range_vectors(uid, query, inr)
            words, rare = fts_ranked(uid, query, limit=5000)
            words = [(e, x) for e, x in words if e in inr]
            hits = wrrf(sem, words, c["w_vec"], word_weight(c, rare))[:100]
        else:
            hits, rare, top_cos, has_words = hybrid(uid, query, top_k=60, with_cos=True)
        ids = [e for e, _ in hits]
        meta = {}
        for i in range(0, len(ids), 400):
            ch = ids[i:i + 400]
            for rid, eid, ts, raw, kind, src in conn.execute(
                    "SELECT rowid, event_id, time_str, raw_dialogue, kind, source FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(ch)), ch):
                meta[eid] = (rid, ts, raw, kind, src)
        # archive steps 1+2: archived raw text -> real snippet; old date or nothing found -> keyword search in event_archive
        from app import archive_recall as _ar
        for e, v in list(meta.items()):
            if _ar.is_marker(v[2]):
                t = _ar.full_text(conn, e)
                if t:
                    meta[e] = (v[0], v[1], t, v[3], v[4])
    finally:
        conn.close()
    if rng:
        hits = [(e, s) for e, s in hits if e in meta and rng[0] <= meta[e][0] <= rng[1]]
        return {"mode": "drilldown", "parent_id": parent_id, "groups": [],
                "results": [{"event_id": e, "score": round(s, 5), "source": "personal", "summary": _snippet(meta[e][2], query),
                             "metadata": {"time_str": meta[e][1]}} for e, s in hits[:top_k]]}
    _out = _grouped_rest(uid, query, top_k, hits, meta, l1, l2, v2t, top_cos, hits_per_group)
    from app import archive_recall as _ar
    arch = _ar.search(uid, query, limit=5) if (not _out.get("results") or _ar.is_old(query) or missing_terms(uid, query)) else []
    if arch:
        seen = {r.get("event_id") for r in _out.get("results") or []}
        add = [{"event_id": a["event_id"], "score": a["score"], "source": "archive", "archived": True, "summary": a["snippet"],
                "metadata": {"time_str": a["time_str"]}} for a in arch if a["event_id"] not in seen]
        if add:
            _out["results"] = [x for x in add if x["score"] >= 0.99] + (_out.get("results") or []) + [x for x in add if x["score"] < 0.99]
            _out["archive"] = add
            _out["archive_note"] = "raw text older than 90 days, found by keywords in the archive (no vectors); open with GET /event/{id}"
    return _out


def _grouped_rest(uid, query, top_k, hits, meta, l1, l2, v2t, top_cos, hits_per_group):
    miss = missing_terms(uid, query)
    if top_cos < cfg()["min_cos"] or (top_cos < cfg()["weak_cos"] and miss):
        return {"mode": "grouped", "groups": [], "results": [], "no_confident_match": True,
                "explanation": "Точных совпадений нет. Слабые похожие записи не показаны, чтобы не путать.",
                "note": f"best similarity {top_cos:.2f}; words never seen in memory: {', '.join(miss) or '-'}",
                "deep_search": {"available": True,
                                "how": "Ask the user first. Then POST /api/v7/memory/recall_later {user_id, query}: a delayed "
                                       "cheap agent (5-30 lens steps) writes a report with sources. Poll GET /api/v7/memory/recall_later/{job_id}; also arrives later in /memory as 'remembered'."}}
    try:
        from app import semantic as _sem
        _ord, sup = _sem.supersede(uid, [e for e, _ in hits])
    except Exception:
        sup = {}
    crit = _crit(uid)
    if is_exact(query):
        return {"mode": "exact", "groups": [], "results": [
            {"event_id": e, "score": round(s, 5), "source": "personal", "summary": _snippet(meta[e][2], query),
             "metadata": {"time_str": meta[e][1]}} for e, s in hits[:top_k] if e in meta]}
    groups = {}
    for e, s in hits:
        if e not in meta:
            continue
        rid = meta[e][0]
        cover = [x for x in l1 if x[4] <= rid <= x[5]]
        par = min(cover, key=lambda x: x[5] - x[4]) if cover else None
        key = par[0] if par else "_none"
        if par and par[0] in v2t:
            par = (par[0], par[1], v2t[par[0]][0] + " — " + v2t[par[0]][1], par[3], par[4], par[5])
        g = groups.setdefault(key, {"parent_id": key if par else None, "level": "L1" if par else None,
                                    "title": ((par[1] or "") + ": " + (par[2] or "").strip().split("\n")[0][:160]) if par else "(без выжимки)",
                                    "summary": (par[2] or "")[:400] if par else "", "date": par[3] if par else None,
                                    "hits": 0, "score": 0.0, "best": []})
        if par:
            l2c = [x for x in l2 if x[4] <= rid <= x[5]]
            if l2c and "l2" not in g:
                b = min(l2c, key=lambda x: x[5] - x[4])
                g["l2"] = {"id": b[0], "period": f"{b[2]} — {b[3]}", "text": (b[6] or "")[:200]}
        g["hits"] += 1
        g["score"] += s
        if len(g["best"]) < hits_per_group:
            g["best"].append(_tags({"event_id": e, "time_str": meta[e][1], "snippet": _snippet(meta[e][2], query)}, meta[e], sup, crit))
    out = sorted(groups.values(), key=lambda g: -g["score"])[:top_k]
    for g in out:
        g["score"] = round(g["score"], 5)
    flat = [{"event_id": b["event_id"], "score": g["score"], "source": "personal", "summary": b["snippet"],
             "metadata": {"time_str": b["time_str"], "parent_id": g["parent_id"]}} for g in out for b in g["best"][:1]]
    return {"mode": "grouped", "groups": out, "results": flat,
            "hint": "pick a group and call again with parent_id to search inside it"}


def _range_vectors(uid, query, ids):
    """Exact cosine over the parent's events only (HNSW cannot return k close to index size)."""
    import numpy as np
    from app import semantic as _sem
    tag = _sem.active_tag()
    with _sem.STORE.lock:
        e = _sem.STORE._load(tag, _sem.account_name(uid))
        if not e:
            return []
        lab = [(eid, e["pos"][eid]) for eid in ids if eid in e["pos"]]
        if not lab:
            return []
        vecs = np.asarray(e["index"].get_items([l for _, l in lab]), dtype=np.float32)
    q = _sem.embed([query], tag)[0]
    vecs /= np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)
    sims = vecs @ q
    order = np.argsort(-sims)[:200]
    return [(lab[i][0], float(sims[i])) for i in order]


_DEC = re.compile(r"^\s*Q:\s*(Решение|Итог|Critical|TASK|Решили|Вывод|L1 и critical)|\b(critical|decision)\b", re.I)


def _tags(d, m, sup, crit=()):
    """date/source/kind label; 'superseded_by' marks an older record with a newer one on the same subject (output only)."""
    kind, src, raw = (m[3] or ""), (m[4] or ""), (m[2] or "")[:300]
    d["source"] = src or None
    d["kind"] = kind or None
    if d["event_id"] in crit:
        d["label"] = "critical"
    elif kind.lower() in ("decision", "task"):
        d["label"] = "decision"
    else:
        d["label"] = "decision?" if _DEC.search(raw) else "discussion"
    if d["event_id"] in sup:
        d["superseded_by"] = sup[d["event_id"]]
    return d


def missing_terms(uid, query):
    """Informative query words that occur nowhere in the user's memory."""
    try:
        conn = sqlite3.connect(_db(uid), timeout=10)
        try:
            return [t for t, st, _l in query_terms(query) if not conn.execute(
                "SELECT 1 FROM events_fts_stem WHERE events_fts_stem MATCH ? LIMIT 1", ('"' + st.replace('"', '') + '"',)).fetchone()]
        finally:
            conn.close()
    except Exception:
        return []


# ---------------- v3 chunks. T95: 350/70, parent score before RRF. ----------------
# A chunk is 320-360 characters (target 350) with a 70-character overlap.
# The cut is the nearest sentence end or space inside that window.
# count_tokens, when given, shrinks a piece so it stays within the model limit.
CHUNK_LO, CHUNK_HI, CHUNK_TARGET, CHUNK_OVERLAP = 300, 360, 350, 70
CHUNK_CAP = 40
TOKEN_LIMIT = 128
PARENT_COS_FLOOR = 0.45
PARENT_BONUS = 0.03


def _boundary(text, origin):
    """Cut index after origin. Short tails stay whole. Otherwise the nearest .!? newline or space in [300..360]."""
    n = len(text)
    if origin >= n:
        return n
    if n - origin <= CHUNK_HI:
        return n
    lo = origin + CHUNK_LO
    hi = min(n, origin + CHUNK_HI)
    target = origin + CHUNK_TARGET
    best = None
    for i in range(lo, hi):
        ch = text[i]
        if ch in ".!?\n":
            pos, kind = i + 1, 0
        elif ch == " ":
            pos, kind = i, 1
        else:
            continue
        if pos <= origin:
            continue
        cand = (abs(pos - target), kind, pos)
        if best is None or cand < best:
            best = cand
    return best[2] if best else min(n, origin + CHUNK_TARGET)


def _fit_token_limit(text, count_tokens, limit):
    """Shrink to the longest prefix the tokenizer accepts. No counter means the char cut stands."""
    if not text or count_tokens is None:
        return text
    if count_tokens(text) <= limit:
        return text
    lo, hi, best = 1, len(text), 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if count_tokens(text[:mid]) <= limit:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    window = text[:best]
    snap = max(window.rfind(". "), window.rfind("! "), window.rfind("? "), window.rfind("\n"), window.rfind(" "))
    if snap >= int(best * 0.6):
        if window[snap] == " ":
            best = snap
        else:
            best = snap + 1
    return text[:max(1, best)]


def _chunks(text, count_tokens=None, token_limit=TOKEN_LIMIT):
    t = text or ""
    if not str(t).strip():
        return []
    if len(t) <= CHUNK_HI and (count_tokens is None or count_tokens(t) <= token_limit):
        return [t]
    out, i, n, guard = [], 0, len(t), 0
    while i < n and len(out) < CHUNK_CAP:
        guard += 1
        if guard > n + 5:
            break
        end = _boundary(t, i)
        if end <= i:
            end = min(n, i + 1)
        fitted = _fit_token_limit(t[i:end], count_tokens, token_limit)
        if not fitted:
            i += 1
            continue
        out.append(fitted)
        end = i + len(fitted)
        if end >= n:
            break
        nxt = end - CHUNK_OVERLAP
        if nxt <= i:
            nxt = i + 1
        i = nxt
    return out


def parent_score(chunk_hits, event_hits, floor=PARENT_COS_FLOOR, bonus=PARENT_BONUS):
    """One score per parent event, before RRF.

    score = max(chunk cosines, whole-event cosine) + bonus * ln(1 + N_hits).
    N_hits counts chunks at or above the floor. The whole-event cosine is only a candidate for the max.
    """
    import math
    chunks = {}
    for cid, cos in chunk_hits or []:
        eid = str(cid).rsplit("#", 1)[0]
        chunks.setdefault(eid, []).append(float(cos))
    events = {}
    for eid, cos in event_hits or []:
        events[str(eid).rsplit("#", 1)[0]] = float(cos)
    scored = []
    for eid in set(chunks) | set(events):
        cs = chunks.get(eid) or []
        cands = list(cs)
        if eid in events:
            cands.append(events[eid])
        if not cands:
            continue
        n_hits = sum(1 for c in cs if c >= floor)
        scored.append((eid, max(cands) + bonus * math.log(1.0 + n_hits)))
    scored.sort(key=lambda x: -x[1])
    return scored


def flip_active_where_indexed(conn, table):
    """pending_vector is written on create and never read by search. Flip it where a vector row exists."""
    if not table or not str(table).replace("_", "").isalnum():
        return 0
    try:
        cur = conn.execute(
            "UPDATE event_metadata SET status='active' "
            "WHERE coalesce(status,'') IN ('pending_vector','') "
            "AND event_id IN (SELECT event_id FROM %s)" % table
        )
        return cur.rowcount
    except sqlite3.Error:
        return 0


def _chunk_name(uid):
    from app.semantic import account_name
    return account_name(uid) + "__chunks"


def _bump_chunk_row(conn, rowid):
    conn.execute("CREATE TABLE IF NOT EXISTS events_fts_stem_state (k TEXT PRIMARY KEY, v INTEGER)")
    cur = conn.execute("SELECT v FROM events_fts_stem_state WHERE k='chunk_rowid'").fetchone()
    have = int(cur[0]) if cur and cur[0] is not None else 0
    if int(rowid) >= have:
        conn.execute("INSERT OR REPLACE INTO events_fts_stem_state VALUES ('chunk_rowid', ?)", (int(rowid),))


def event_text(raw, archived_raw="", body_z=None):
    """Hot dialogue, or the archived body when the hot row is only the marker."""
    raw = raw or ""
    if not raw.startswith("[archived]"):
        return raw
    if archived_raw:
        return archived_raw
    if body_z:
        try:
            return zlib.decompress(body_z).decode("utf-8")
        except Exception:
            return ""
    return ""


def build_chunks(uid, since_rowid=0, threads=2, batch=64, conn=None, reset=False, count_tokens=None):
    """Per-chunk vectors in <account>__chunks (the event index is not touched).

    reset replaces that chunk index. A later write appends with append_event_chunks.
    An archived marker is chunked from event_archive, not from the marker line.
    """
    from app import semantic as _sem
    own = conn is None
    conn = conn or sqlite3.connect(_db(uid), timeout=30)
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_metadata'"
    ).fetchone():
        if own:
            conn.close()
        return 0, 0
    conn.execute("CREATE TABLE IF NOT EXISTS events_fts_stem_state (k TEXT PRIMARY KEY, v INTEGER)")
    has_arch = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_archive'").fetchone()
    if has_arch:
        rows = conn.execute(
            "SELECT e.rowid, e.event_id, e.raw_dialogue, coalesce(a.raw_dialogue,''), a.body_z "
            "FROM event_metadata e LEFT JOIN event_archive a ON a.event_id=e.event_id "
            "WHERE e.rowid > ? ORDER BY e.rowid",
            (since_rowid,),
        ).fetchall()
    else:
        rows = [(r, e, raw, "", None) for r, e, raw in conn.execute(
            "SELECT rowid, event_id, raw_dialogue FROM event_metadata WHERE rowid > ? ORDER BY rowid",
            (since_rowid,),
        ).fetchall()]
    tag, name = _sem.active_tag(), _chunk_name(uid)
    if reset and int(since_rowid or 0) == 0:
        _sem.STORE.reset(tag, name)
    ids, texts = [], []
    for row in rows:
        _r, eid, raw = row[0], row[1], row[2]
        arch = row[3] if len(row) > 3 else ""
        blob = row[4] if len(row) > 4 else None
        body = event_text(raw, arch, blob)
        if not body or body.startswith("[archived]"):
            continue
        for k, ch in enumerate(_chunks(body, count_tokens=count_tokens)):
            ids.append("%s#%d" % (eid, k))
            texts.append(ch)
    for nbatch, i in enumerate(range(0, len(ids), batch)):
        vecs = _sem.embed(texts[i:i + batch], tag, threads=threads)
        _sem.STORE.add(tag, name, ids[i:i + batch], vecs, save=False)
        if nbatch and nbatch % 8 == 0:
            _sem.STORE.save(tag, name)
    if ids:
        _sem.STORE.save(tag, name)
    if rows:
        _bump_chunk_row(conn, rows[-1][0])
        conn.commit()
    if own:
        conn.close()
    return len(rows), len(ids)


def append_event_chunks(uid, event_id, text, tag=None):
    """One new or rewritten event. Same chunk ids are replaced. The event index is not touched."""
    from app import semantic as _sem
    parts = _chunks(text or "")
    if not parts or not event_id:
        return 0
    tag = tag or _sem.active_tag()
    ids = ["%s#%d" % (event_id, k) for k in range(len(parts))]
    vecs = _sem.embed(parts, tag)
    _sem.STORE.add(tag, _chunk_name(uid), ids, vecs, save=True)
    try:
        conn = sqlite3.connect(_db(uid), timeout=30)
        try:
            row = conn.execute("SELECT rowid FROM event_metadata WHERE event_id=?", (event_id,)).fetchone()
            if row:
                _bump_chunk_row(conn, row[0])
                conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print("[search_v2] chunk watermark skipped: %s" % type(exc).__name__, flush=True)
    return len(parts)


def chunk_events(uid, query, k=100):
    """Chunk hits grouped by parent event, then one slot each. Returns ([(eid, score)], qvec).

    The whole-event vector is one more candidate for the same event. An empty chunk index
    falls back to that event index so search still answers.
    """
    from app import semantic as _sem
    try:
        conn = sqlite3.connect(_db(uid), timeout=10)
        st = conn.execute("SELECT v FROM events_fts_stem_state WHERE k='chunk_rowid'").fetchone()
        mx = conn.execute("SELECT max(rowid) FROM event_metadata").fetchone()[0] or 0
        if st and mx > st[0] and mx - st[0] <= 50:
            build_chunks(uid, st[0], conn=conn)
        conn.close()
    except Exception as e:
        print("[search_v2] chunk sync skipped: %s" % type(e).__name__, flush=True)
    tag = _sem.active_tag()
    vec = _sem.embed([query], tag)[0]
    width = max(int(k or 1), 100)
    name = _sem.account_name(uid)
    chunk_hits = _sem.STORE.search(tag, _chunk_name(uid), vec, k=width)
    event_hits = _sem.STORE.search(tag, name, vec, k=width)
    prefix = str(uid) + "::"

    def _own(eid):
        return str(eid).startswith(prefix)

    chunk_hits = [(c, s) for c, s in chunk_hits if _own(str(c).rsplit("#", 1)[0])]
    event_hits = [(e, s) for e, s in event_hits if _own(e)]
    if not chunk_hits:
        return event_hits[:k], vec
    return parent_score(chunk_hits, event_hits)[:k], vec


def build_l1_v2(uid):
    """Extractive titles for L1 rows: top distinctive words + first real user questions from the records
    themselves. NEW table summary_l1_v2; summary_l1 and raw records are not modified."""
    import math, collections
    conn = sqlite3.connect(_db(uid), timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS summary_l1_v2 (session_id TEXT PRIMARY KEY, title TEXT, summary TEXT, built_at TEXT)")
    n = conn.execute("SELECT count(*) FROM event_metadata").fetchone()[0] or 1
    df = collections.Counter()
    docs = {}
    for rid, raw in conn.execute("SELECT rowid, raw_dialogue FROM event_metadata"):
        q = (raw or "").split("\nA:")[0]
        st = {stem(t) for t in tokens(q) if t.lower() not in STOP and t.lower() not in STOP_TITLE and len(t) > 3}
        docs[rid] = (q, st)
        df.update(st)
    made = 0
    for sid, a, b in conn.execute("SELECT session_id, from_rowid, to_rowid FROM summary_l1 WHERE from_rowid IS NOT NULL").fetchall():
        tf, qs, orig = collections.Counter(), [], {}
        for rid in range(a, b + 1):
            if rid not in docs:
                continue
            q, st = docs[rid]
            tf.update(st)
            for t in tokens(q):
                orig.setdefault(stem(t), t.lower())
            qq = re.sub(r"\s+", " ", q.replace("Q:", "")).strip()
            if len(qq) >= 25 and not qq.startswith(("[", "{", "#", "`", "=")):
                qs.append(qq[:140])
        if not tf:
            continue
        top = sorted(tf, key=lambda s: -(tf[s] * math.log(n / (1 + df[s]))))[:5]
        title = ", ".join(orig.get(s, s) for s in top)
        summary = " | ".join(qs[:4])
        conn.execute("INSERT OR REPLACE INTO summary_l1_v2 VALUES (?,?,?,datetime('now'))", (sid, title, summary))
        made += 1
    conn.commit()
    conn.close()
    return made


def _crit(uid):
    try:
        from app.recall_polish import _crit_ids
        return set(_crit_ids(uid) or [])
    except Exception:
        return set()



# ---------------- GB-33 core_search: explicit context, raw signals (for a later learned ranker) ----------------
def core_search(ctx, query, k=40, weights=None, vec=None, rrf_k=60):
    """ctx = {"db_path", "evec_path" (optional), "uid" (event_id prefix), "hnsw": (tag, name) optional}.
    No module-global paths. Returns {"ids": [event_id...], "signals": {event_id: {bm25_q, bm25_a, s_q, s_a,
    fts_rank, vec_rank, rrf}}}. Read-only; does not apply line visibility, dedup or recency (callers do)."""
    from app import semantic as _sem, evec as _ev
    w = dict({"w_fts": 1.25, "w_vec": 1.0}, **(weights or {}))
    sig = {}
    terms = query_terms(query)
    fts = []
    if terms:
        expr = " OR ".join('"' + s.replace('"', '') + '"' for _t, s, _l in terms[:12])
        conn = sqlite3.connect("file:%s?mode=ro" % ctx["db_path"], uri=True, timeout=10)
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='events_fts_qa'").fetchone():
                rows = conn.execute("SELECT event_id, bm25(events_fts_qa, 0.0, 1.5, 1.0), bm25(events_fts_qa, 0.0, 1.0, 0.0), "
                                    "bm25(events_fts_qa, 0.0, 0.0, 1.0) FROM events_fts_qa WHERE events_fts_qa MATCH ? "
                                    "ORDER BY bm25(events_fts_qa, 0.0, 1.5, 1.0) LIMIT ?", (expr, k)).fetchall()
                fts = [(e, -b, -bq, -ba) for e, b, bq, ba in rows]
            else:
                rows = conn.execute("SELECT event_id, bm25(events_fts_stem) FROM events_fts_stem WHERE events_fts_stem MATCH ? "
                                    "ORDER BY bm25(events_fts_stem) LIMIT ?", (expr, k)).fetchall()
                fts = [(e, -b, -b, None) for e, b in rows]
        finally:
            conn.close()
    for r, (e, _b, bq, ba) in enumerate(fts):
        sig.setdefault(e, {})
        sig[e].update(bm25_q=bq, bm25_a=ba, fts_rank=r + 1)
    if vec is None:
        vec = _sem.embed([query])[0]
    vl = _ev.search_qa(ctx.get("evec_path"), vec, k=k) if ctx.get("evec_path") else None
    if vl is None and ctx.get("hnsw"):
        vl = [(e, s, None, s) for e, s in _sem.STORE.search(ctx["hnsw"][0], ctx["hnsw"][1], vec, k=k)]
    uid = ctx.get("uid")
    vl = [x for x in (vl or []) if not uid or str(x[0]).startswith(str(uid) + "::")]
    for r, (e, sq, sa, _sv) in enumerate(vl):
        sig.setdefault(e, {})
        sig[e].update(s_q=sq, s_a=sa, vec_rank=r + 1)
    for e, d in sig.items():
        d.setdefault("fts_rank", None); d.setdefault("vec_rank", None)
        d.setdefault("bm25_q", None); d.setdefault("bm25_a", None); d.setdefault("s_q", None); d.setdefault("s_a", None)
        d["rrf"] = ((w["w_fts"] / (rrf_k + d["fts_rank"]) if d["fts_rank"] else 0.0)
                    + (w["w_vec"] / (rrf_k + d["vec_rank"]) if d["vec_rank"] else 0.0))
    ids = sorted(sig, key=lambda e: -sig[e]["rrf"])
    return {"ids": ids, "signals": sig}
