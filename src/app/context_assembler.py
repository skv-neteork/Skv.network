"""GB-33 tier-1 context assembler: the automatic context a turn gives.

Switch: SKV_ASSEMBLER=new|old (default old). With "old" nothing here runs and the turn uses the
/search path as before. memory_search (tier 2) and recall_later (tier 3) never call this module.

Interface
    assemble(account, user_message, search_as="", recent_turns=None, budget_chars=1500) -> [fact]
        fact = {"ev", "event_id", "date", "text", "score", "why"}; texts trimmed to fit budget_chars.
    turn_hits(account, user_message, search_as, recent_turns, keep=8) -> rows in the shape rest_turn._hits
        returns ({"event_id","time","score","summary","source"}) so the turn chain after it is unchanged.
    sa_nudge(user_message, search_as) -> next_step line or "".

Stages (each behind its own flag; defaults in DEF, env wins):
    1. query      message + agent search_as forms; short/pointer message -> window vector
                  0.65*msg + 0.25*prev1 + 0.10*prev2 and words of msg + prev1   (SKV_CA_WINDOW)
    2. retrieve   CORE search_v2.hybrid per query string (stemmed FTS5 + vectors, weighted RRF; core flags
                  SKV_CORE_EVEC / SKV_CORE_RRF2 apply to all tiers); optional association expansion,
                  FTS only, weight 0.3                                          (SKV_CA_ASSOC)
    3. fuse       RRF k=60 over message (0.3 when search_as is given) and search_as forms (1.0); no recency
                  term; optional L1 intersection boost x1.5                     (SKV_CA_L1BOOST)
    4. shape      line visibility, quote/echo derank, max 2 per episode / 3 per day (shared helpers)
    5. arbiter    final 5: <= 2 from the last 50 turns unless status/pointer; near-duplicate drop (SKV_CA_ARBITER)
The frame (board, critical, layers) is added by the turn chain elsewhere and is not duplicated here.
"""
import math
import os
import re
import sqlite3

import numpy as np

DEF = {"SKV_CA_WINDOW": "1", "SKV_CA_ASSOC": "0", "SKV_CA_ARBITER": "0", "SKV_CA_L1BOOST": "0",
       "SKV_CA_LINKS": "0", "SKV_CA_W_LINK": "0.3", "SKV_CA_TASKW": "0",
       "SKV_CA_W_MSG_WITH_SA": "0.3", "SKV_CA_W_WINDOW": "0.6", "SKV_CA_POOL": "40", "SKV_CA_DUP": "0.90"}
RRF_K = 60
WIN = (0.65, 0.25, 0.10)
ASSOC_DIR = "/data/skv/assoc"
_POINTER = re.compile(r"(?:^|\s)(там|это|этом|этого|его|ним|нему|помнишь|что с|ну что|а почему|а что)(?=\s|$|[?!.,])", re.I)
_STATUS = re.compile(r"(ну что|что там|сегодня|статус|вчера|как дела|что нового|итог)", re.I)


def mode():
    m = (os.environ.get("SKV_ASSEMBLER") or "old").strip().lower()
    return "new" if m == "new" else "old"


def _opt(name):
    return os.environ.get(name, DEF.get(name, ""))


def _on(name):
    return str(_opt(name)).strip().lower() in ("1", "on", "true", "yes")


def _f(name):
    try:
        return float(_opt(name))
    except (TypeError, ValueError):
        return float(DEF[name])


# ---------------- stage 1: query ----------------
def is_short_pointer(msg):
    from app import search_v2 as V2
    m = (msg or "").strip()
    if not m:
        return False
    return len(V2.query_terms(m)) < 4 or bool(_POINTER.search(" " + m.lower()))


def sa_forms(search_as, message=""):
    if not search_as or str(search_as).strip() == "-":
        return []
    from app import q2s
    return q2s.sanitize(search_as, message)


def window_vec(msg, recent):
    from app import semantic as S
    texts = [msg] + [r for r in (recent or [])[:2] if (r or "").strip()]
    V = S.embed(texts)
    v = sum(WIN[i] * V[i] for i in range(len(texts)))
    n = float(np.linalg.norm(v))
    return v / n if n else V[0]


# ---------------- stage 2: retrieve (CORE) ----------------
# Retrieval itself is the shared core (search_v2.hybrid: stemmed FTS5 + vectors, weighted RRF), the same
# code memory_search and recall_later use. Core changes are switched by SKV_CORE_EVEC / SKV_CORE_RRF2.
def _core(uid, text, pool, vec=None, weights=None):
    from app import search_v2 as V2, semantic as S
    tok = S.QVEC.set(vec) if vec is not None else None
    tw = V2.WEIGHTS.set(weights) if weights else None
    try:
        return V2.hybrid(uid, text, top_k=pool)[0]
    finally:
        if tok is not None:
            S.QVEC.reset(tok)
        if tw is not None:
            V2.WEIGHTS.reset(tw)


def _words(uid, text, k):
    from app import search_v2 as V2
    words, rare = V2.fts_ranked(uid, text, limit=k)
    return words[:k], rare


def _assoc_terms(acct, text, seeds=3, per=2, min_npmi=0.35):
    """Google ref: up to 3 rarest query terms, 2 neighbours each with co_count >= 3 and npmi >= 0.35."""
    p = os.path.join(ASSOC_DIR, acct + ".sqlite")
    if not os.path.exists(p):
        return []
    from app import search_v2 as V2
    qt = list({s.lower() for _o, s, _l in V2.query_terms(text)})
    if not qt:
        return []
    c = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
    try:
        seed = [r[0] for r in c.execute("SELECT term FROM term_df WHERE term IN (%s) ORDER BY df ASC LIMIT ?"
                                        % ",".join("?" * len(qt)), qt + [seeds])]
        out = []
        for t in seed:
            for (b,) in c.execute("SELECT term_b FROM term_cooc WHERE term_a=? AND co_count>=3 AND npmi>=? "
                                  "ORDER BY npmi DESC LIMIT ?", (t, min_npmi, per)):
                if b not in qt and b not in out:
                    out.append(b)
    finally:
        c.close()
    return out


# ---------------- stage 3: fuse ----------------
def rrf(lists, k=RRF_K):
    sc = {}
    for w, lst in lists:
        for r, (e, _s) in enumerate(lst or []):
            sc[e] = sc.get(e, 0.0) + w / (k + r + 1)
    return sorted(sc.items(), key=lambda x: -x[1])


def link_rrf_list(lists):
    """Append breadcrumb neighbours of the top 5 fused ids. Flag SKV_CA_LINKS defaults off.

    Weight is SKV_CA_W_LINK (default 0.3). A failure leaves the lists unchanged.
    """
    try:
        if not _on("SKV_CA_LINKS"):
            return lists
        seeds = [e for e, _s in rrf(lists)[:5]]
        if not seeds:
            return lists
        from app.breadcrumbs import neighbours, open_ro
        conn = open_ro()
        if conn is None:
            return lists
        try:
            rows = neighbours(conn, seeds, limit=20)
        finally:
            conn.close()
        extra = [(str(eid), float(w)) for eid, w in (rows or []) if eid]
        if extra:
            lists.append((_f("SKV_CA_W_LINK"), extra))
    except Exception:
        return lists
    return lists


def task_weight_fused(uid, query, fused):
    """Scale fused scores by board-task weight.

    SKV_CA_TASKW defaults off, and then this does not open a database.
    """
    try:
        if not _on("SKV_CA_TASKW"):
            return fused
        from app.board_tasks import scale_fused
        return scale_fused(uid, query, fused)
    except Exception:
        return fused


def _l1_boost(uid, conn, fused, vec, factor=1.5):
    from app import semantic as S
    try:
        top = S.search_l1(uid, vec, k=5)
    except Exception:
        return fused
    rows = []
    for it in top or []:
        try:
            r = conn.execute("SELECT from_rowid, to_rowid FROM summary_l1 WHERE rowid=?",
                             (int(str(it[0]).split(":")[-1]),)).fetchone()
            if r and r[0] is not None:
                rows.append(r)
        except Exception:
            continue
    if not rows:
        return fused
    ids = [e for e, _ in fused]
    rid = {}
    for i in range(0, len(ids), 400):
        ch = ids[i:i + 400]
        for e, r in conn.execute("SELECT event_id, rowid FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(ch)), ch):
            rid[e] = r
    out = [(e, s * factor if any(a <= rid.get(e, -1) <= b for a, b in rows) else s) for e, s in fused]
    return sorted(out, key=lambda x: -x[1])


# ---------------- stage 5: arbiter ----------------
def arbiter(uid, conn, rows, message, status, n=5):
    from app import semantic as S, evec as EV
    maxr = conn.execute("SELECT max(rowid) FROM event_metadata").fetchone()[0] or 0
    e = EV.load(S.account_name(uid))
    pos = {x: i for i, x in enumerate(e["ids"])} if e else {}
    first = {}
    if e:
        own = e["own"]
        for r in range(len(own)):
            first.setdefault(int(own[r]), r)
    out, kept, recent = [], [], 0
    for h in rows:
        eid = h.get("event_id")
        r = conn.execute("SELECT rowid FROM event_metadata WHERE event_id=?", (eid,)).fetchone()
        isrec = bool(r and r[0] > maxr - 50)
        v = None
        if e and eid in pos and pos[eid] in first:
            v = e["M"][first[pos[eid]]]
        if v is not None and any(float(v @ k) >= _f("SKV_CA_DUP") for k in kept):
            continue
        if not status and isrec and recent >= 2:
            continue
        out.append(h)
        recent += isrec
        if v is not None:
            kept.append(v)
        if len(out) >= n:
            break
    return out + [h for h in rows if h not in out]


# ---------------- pipeline ----------------
def rank(uid, user_message, search_as="", recent_turns=None):
    """Superstructure over the core: -> (ranked [(event_id, score)], info)."""
    from app import semantic as S
    pool = int(_f("SKV_CA_POOL"))
    msg = (user_message or "").strip()[:500]
    forms = sa_forms(search_as, msg)
    short = is_short_pointer(msg)
    lists, info = [], {"short": short, "forms": len(forms), "window": False}
    w_msg = _f("SKV_CA_W_MSG_WITH_SA") if forms else 1.0
    if msg:
        recent = [r for r in (recent_turns or []) if (r or "").strip()]
        if short and not forms and recent and _on("SKV_CA_WINDOW"):
            vec = window_vec(msg, recent)
            # The message's own search always stays (a 2-word direct query like "первый пользователь" is also
            # "short", and replacing it with the window let unrelated recent lines push the gold out: gold8 6/8).
            # Window = extra list; Google ref weights inside it: vectors lead (w_fts 0.8 / w_vec 1.3).
            pointer = bool(_POINTER.search(" " + msg.lower()))
            if not pointer:   # pointer word (там/это/его/...) = true follow-up: the window replaces the message
                lists.append((w_msg, _core(uid, msg, pool)))
            info["pointer"] = pointer
            lists.append((1.0 if pointer else _f("SKV_CA_W_WINDOW"), _core(uid, (msg + " " + recent[0])[:500], pool, vec, {"w_fts": 0.8, "w_vec": 1.3})))
            info["window"] = True
            info["vec"] = vec
        else:
            lists.append((w_msg, _core(uid, msg, pool)))
    for f in forms:
        lists.append((1.0, _core(uid, f, pool)))
    if _on("SKV_CA_L1BOOST") and "vec" not in info:
        info["vec"] = S.embed([forms[0] if forms else msg])[0]
    if _on("SKV_CA_ASSOC"):
        nb = _assoc_terms(S.account_name(uid), " ".join([msg] + forms))
        if nb:
            lists.append((0.45, _words(uid, " ".join(nb), pool)[0]))
            info["assoc"] = nb
    try:
        lists = link_rrf_list(lists)
    except Exception:
        pass
    pre = rrf(lists)
    fused = pre
    try:
        fused = task_weight_fused(uid, " ".join(x for x in [msg] + list(forms) if x), fused)
    except Exception:
        fused = pre
    try:
        if (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.signal_log import note_fused
            note_fused(fused, pre=pre, query=msg, search_as=" ".join(x for x in list(forms) if x))
    except Exception:
        pass
    try:
        if (os.environ.get("SKV_VOCAB_FALLBACK") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.vocab_fallback import augment_fused
            fused, info = augment_fused(uid, msg, " ".join(x for x in list(forms) if x), fused, info)
    except Exception:
        pass
    try:
        if (os.environ.get("SKV_PARABOLA") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.parabola import augment_fused as _parabola
            fused, info = _parabola(uid, msg, " ".join(x for x in list(forms) if x), fused, info)
    except Exception:
        pass
    return fused, info


def retrieve(uid, user_message, search_as="", recent_turns=None, keep=8):
    """Ranked, shaped hits in the /search result shape (event_id, score, summary, metadata.time_str)."""
    from app import search_pack as SP, search_text as ST, search_v2 as V2
    fused, info = rank(uid, user_message, search_as, recent_turns)
    if not fused:
        return [], info
    conn = sqlite3.connect("file:%s?mode=ro" % V2._db(uid), uri=True, timeout=10)
    try:
        if _on("SKV_CA_L1BOOST") and info.get("vec") is not None:
            fused = _l1_boost(uid, conn, fused, info["vec"])
        rows = ST._out(uid, fused[:60])
        q = " ".join([user_message or ""] + sa_forms(search_as, user_message))
        div = SP.diversify(rows, q, None, gap=3)
        if _on("SKV_CA_ARBITER"):
            status = bool(_STATUS.search(user_message or "")) or info["short"]
            div = arbiter(uid, conn, div, user_message, status)
    finally:
        conn.close()
    pack = SP.package(uid, div[:keep], q)
    out = []
    for h in pack.get("hits") or []:
        content = h.get("content")
        if content is None:
            content = ((h.get("centre") or {}).get("text") or "")
        out.append({"event_id": h.get("event_id") or h.get("id"), "score": h.get("score"), "source": "personal",
                    "summary": (content or "")[:400], "metadata": {"time_str": h.get("date")}})
    return out, info


def turn_hits(uid, user_message, search_as="", recent_turns=None, keep=8):
    """Rows in the rest_turn._hits shape."""
    res, _info = retrieve(uid, user_message, search_as, recent_turns, keep=keep)
    out, seen = [], set()
    for r in res:
        s = r.get("summary") or ""
        if "[lightweight]" in s[:40]:
            continue
        k = re.sub(r"\s+", " ", re.sub(r"🔐[^\n]*", "", s))[:200]
        if k in seen:
            continue
        seen.add(k)
        out.append({"event_id": r.get("event_id"), "time": (r.get("metadata") or {}).get("time_str") or "",
                    "score": float(r.get("score") or 0), "summary": s, "source": "assembler"})
    return out


def assemble(account, user_message, search_as="", recent_turns=None, budget_chars=1500):
    """Tier-1 facts within budget_chars."""
    rows = turn_hits(account, user_message, search_as, recent_turns)
    facts, used = [], 0
    for r in rows:
        t = re.sub(r"\s+", " ", r["summary"]).strip()
        room = budget_chars - used
        if room < 120:
            break
        t = t[:room]
        used += len(t)
        facts.append({"ev": str(r["event_id"]).split("::")[-1], "event_id": r["event_id"], "date": r["time"],
                      "text": t, "score": r["score"], "why": "assembler"})
    return facts


def sa_nudge(user_message, search_as):
    if mode() != "new" or str(search_as or "").strip():
        return ""
    if not is_short_pointer(user_message):
        return ""
    return ("Short message without search_as: call turn again with search_as = your reading of it "
            "from the previous turns (6-15 words, topic + names).")


# ---------------- offline: association table (separate sqlite) ----------------
def build_assoc(acct, db_path, hub_share=0.15, min_n=3, max_terms=30):
    """term_df + term_cooc(term_a, term_b, co_count, npmi) over one event + the adjacent turn of the same session.
    Writes /data/skv/assoc/<acct>.sqlite only. Hub terms (df > hub_share) are not stored as pairs."""
    from collections import Counter
    from app import search_v2 as V2
    ro = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    rows = ro.execute("SELECT raw_dialogue, coalesce(session_id,'') FROM event_metadata WHERE raw_dialogue IS NOT NULL ORDER BY rowid").fetchall()
    ro.close()
    TS = [(ses, {s.lower() for _o, s, _l in V2.query_terms((raw or "")[:3000])}) for raw, ses in rows]
    N = len(TS)
    DF = Counter()
    for _s, ts in TS:
        DF.update(ts)
    hub = {t for t, n in DF.items() if n > hub_share * N}
    CO = Counter()
    for i, (ses, ts) in enumerate(TS):
        u = set(ts)
        if i + 1 < N and TS[i + 1][0] == ses:
            u |= TS[i + 1][1]
        u = sorted((t for t in u if t not in hub and DF[t] >= min_n), key=lambda t: (DF[t], t))[:max_terms]
        for a in range(len(u)):
            for b in range(a + 1, len(u)):
                CO[(u[a], u[b])] += 1
    os.makedirs(ASSOC_DIR, exist_ok=True)
    p = os.path.join(ASSOC_DIR, acct + ".sqlite")
    tmp = p + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    c = sqlite3.connect(tmp)
    c.execute("CREATE TABLE term_df(term TEXT PRIMARY KEY, df INTEGER)")
    c.execute("CREATE TABLE term_cooc(term_a TEXT, term_b TEXT, co_count INTEGER, npmi REAL)")
    c.executemany("INSERT INTO term_df VALUES (?,?)", list(DF.items()))
    out = []
    for (a, b), n in CO.items():
        if n < min_n:
            continue
        p_ab, p_a, p_b = n / N, DF[a] / N, DF[b] / N
        if p_ab >= 1.0:
            continue
        npmi = math.log(p_ab / (p_a * p_b)) / (-math.log(p_ab))
        out += [(a, b, n, round(npmi, 4)), (b, a, n, round(npmi, 4))]
    c.executemany("INSERT INTO term_cooc VALUES (?,?,?,?)", out)
    c.execute("CREATE INDEX cooc_a ON term_cooc(term_a, npmi)")
    c.commit()
    c.close()
    os.replace(tmp, p)
    return {"events": N, "pairs": len(out) // 2, "hubs": len(hub)}
