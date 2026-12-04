"""GB-35 item 11b: one-step vocab-neighbour fallback. SKV_VOCAB_FALLBACK defaults off.

Used only when direct search is weak or empty. Rare stems (search_v2.stem_ru
via query_terms) pick the top-3 neighbour stems above a cosine threshold.
Their events come from the FTS index. The final order of those hits is the
cosine to the original query only. The neighbour blend is stored as
level_score and is never added into that rank. A hit below the min cosine
to the original query is dropped and keeps a via path (level, source hit
ids). Direct hits stay first, the direct top-1 stays put, at most two
generalized slots sit in the top 5, and nothing extra is returned when
nothing passes. The vocab npz lives next to evec. A missing directory is
not created. This is not a parabola and not a concept layer.
"""
from __future__ import annotations

import os
import sqlite3

import numpy as np

from app.stable_facts import cosine

W0 = 0.70
W1 = 0.30
MIN_Q0 = 0.40
MIN_STEM = 0.55
WEAK_COS = 0.50
MAX_SLOTS = 2
TOP_N = 5
NEIGHBOURS = 3


def enabled():
    return (os.environ.get("SKV_VOCAB_FALLBACK") or "").strip().lower() in ("1", "on", "true", "yes")


def _f(name, default):
    try:
        raw = os.environ.get(name)
        return float(default if raw is None or str(raw).strip() == "" else raw)
    except (TypeError, ValueError):
        return float(default)


def min_q0():
    return _f("SKV_VOCAB_MIN_Q0", MIN_Q0)


def min_stem():
    return _f("SKV_VOCAB_MIN_STEM", MIN_STEM)


def weak_cos():
    return _f("SKV_VOCAB_WEAK_COS", WEAK_COS)


def _acct(uid):
    from app.account_ids import account_name
    return account_name(uid) or "acct"


def vocab_path(uid, directory=None):
    base = directory or os.environ.get("SKV_VOCAB_DIR") or "/data/skv/evec"
    return os.path.join(base, _acct(uid) + ".vocab.npz")


def event_npz_path(uid, directory=None):
    base = directory or os.environ.get("SKV_VOCAB_DIR") or os.environ.get("SKV_STABLE_VEC_DIR") or "/data/skv/evec"
    return os.path.join(base, _acct(uid) + ".npz")


def _score(hit):
    if isinstance(hit, dict):
        return float(hit.get("score") or 0)
    return float(hit[1])


def direct_is_weak(direct, min_strong=2, weak_cos=None):
    """Empty, or fewer than min_strong hits. With weak_cos, only hits at or above it count."""
    rows = list(direct or [])
    if not rows:
        return True
    if weak_cos is None:
        return len(rows) < int(min_strong)
    strong = 0
    for hit in rows:
        try:
            s = _score(hit)
        except (TypeError, ValueError):
            s = 0.0
        if s >= float(weak_cos):
            strong += 1
            if strong >= int(min_strong):
                return False
    return True


def rare_stems(text, df=None, n_docs=None, rare_df=0.02):
    """Content stems from query_terms (stem_ru for Russian). Stops and short words are already gone."""
    from app.search_v2 import query_terms
    stems = [s for _orig, s, _latin in query_terms(text or "")]
    if not stems or df is None or not n_docs:
        return stems
    rare = []
    for s in stems:
        n = int(df.get(s, 0) or 0)
        if n == 0 or (n / float(n_docs)) <= float(rare_df):
            rare.append(s)
    return rare or stems[:1]


def top_neighbours(stem_vecs, vocab_stems, vocab_M, k=NEIGHBOURS, min_cos=MIN_STEM):
    """(stem, cos, vector) for the closest vocab stems, excluding the query stem itself."""
    stems = [str(s) for s in (vocab_stems or [])]
    if not stems or vocab_M is None:
        return []
    M = np.asarray(vocab_M, dtype=np.float32)
    if M.ndim != 2 or M.shape[0] != len(stems):
        return []
    best = {}
    vecs = {}
    for stem, vec in stem_vecs or []:
        key = str(stem)
        for i, name in enumerate(stems):
            if name == key:
                continue
            c = cosine(M[i], vec)
            if c < float(min_cos):
                continue
            if name not in best or c > best[name]:
                best[name] = c
                vecs[name] = np.asarray(M[i], dtype=np.float32).reshape(-1)
    ordered = sorted(best.items(), key=lambda item: (-item[1], item[0]))
    out = []
    for name, c in ordered[: max(0, int(k))]:
        out.append((name, float(c), vecs[name]))
    return out


def anchored_score(sim_q0, sim_q1, w0=W0, w1=W1):
    return float(w0) * float(sim_q0) + float(w1) * float(sim_q1)


def fts_events(conn, stems, limit=20):
    """event ids per stem from events_fts_stem. Missing table -> empty. No CREATE."""
    out = {}
    if conn is None:
        return out
    for stem in stems or []:
        term = str(stem or "").replace('"', "").strip()
        if not term:
            continue
        try:
            rows = conn.execute(
                "SELECT event_id FROM events_fts_stem WHERE events_fts_stem MATCH ? LIMIT ?",
                ('"' + term + '"', int(limit)),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        out[term] = [r[0] for r in rows if r and r[0]]
    return out


def place_generalized(direct, extra, max_slots=MAX_SLOTS, top_n=TOP_N):
    """Direct order first. Top-1 stays. Up to max_slots extras sit inside the top-n head.

    Extra scores are tucked into the gap under the head so a later sort by score
    keeps this order. `anchored` stays the cosine to the original query.
    """
    direct = [h for h in (direct or []) if isinstance(h, dict)]
    have = set()
    clean = []
    for hit in direct:
        ev = str(hit.get("ev") or "")
        if ev and ev in have:
            continue
        if ev:
            have.add(ev)
        clean.append(hit)
    extras = []
    for hit in extra or []:
        if not isinstance(hit, dict):
            continue
        ev = str(hit.get("ev") or "")
        if not ev or ev in have:
            continue
        item = dict(hit)
        item["generalized"] = True
        item["slot"] = "vocab"
        extras.append(item)
        have.add(ev)
        if len(extras) >= int(max_slots):
            break
    if not extras:
        return clean
    if not clean:
        return extras
    n_extra = min(len(extras), int(max_slots), max(0, int(top_n) - 1))
    if n_extra <= 0:
        return clean
    n_head = min(len(clean), max(1, int(top_n) - n_extra))
    head = list(clean[:n_head])
    if str(head[0].get("ev") or "") != str(clean[0].get("ev") or ""):
        head = [clean[0]] + [h for h in head if h.get("ev") != clean[0].get("ev")]
    rest = list(clean[n_head:])
    chosen = extras[:n_extra]
    try:
        hi = float(head[-1].get("score") or 0)
    except (TypeError, ValueError):
        hi = 0.0
    try:
        lo = float(rest[0].get("score") or 0) if rest else hi - 1.0
    except (TypeError, ValueError):
        lo = hi - 1.0
    if hi - lo <= 1e-6:
        lo = hi - (len(chosen) + 1) * 1e-3
    step = (hi - lo) / float(len(chosen) + 1)
    for i, item in enumerate(chosen):
        item["anchored"] = item.get("anchored", item.get("score"))
        item["score"] = hi - step * (i + 1)
    return head + chosen + rest


def expand(direct, query, q0, vocab_stems, vocab_M, events_by_stem, event_vecs,
           min_stem=None, min_q0=None, max_slots=MAX_SLOTS, weak_cos=WEAK_COS, top_n=TOP_N,
           w0=W0, w1=W1, neighbours=None, stem_vecs=None, assume_weak=False, resolve_events=None):
    """One expansion step. assume_weak skips the gate (the caller already judged it).

    events_by_stem is the FTS result: stem -> [event_id]. resolve_events(stems)
    is called only after the gate passes, and only when events_by_stem is None.
    """
    direct = [dict(h) for h in (direct or []) if isinstance(h, dict)]
    floor_q = MIN_Q0 if min_q0 is None else float(min_q0)
    floor_s = MIN_STEM if min_stem is None else float(min_stem)
    if not assume_weak and not direct_is_weak(direct, weak_cos=weak_cos):
        return direct, {"triggered": False, "added": []}
    if neighbours is None:
        neighbours = top_neighbours(
            stem_vecs or [], vocab_stems, vocab_M, k=NEIGHBOURS, min_cos=floor_s,
        )
    if not neighbours:
        return direct, {"triggered": True, "added": []}
    if events_by_stem is None:
        events_by_stem = resolve_events([n[0] for n in neighbours]) if resolve_events else {}
    source_ids = [str(h.get("ev")) for h in direct if h.get("ev")]
    best = {}
    for stem, _stem_cos, q1 in neighbours:
        for eid in (events_by_stem or {}).get(stem) or []:
            ev = str(eid)
            vec = (event_vecs or {}).get(ev)
            if vec is None:
                continue
            s0 = cosine(vec, q0)
            if s0 < floor_q:
                continue
            s1 = cosine(vec, q1)
            # Kept for debug. Rule (a): this blend is not the rank.
            level_score = anchored_score(s0, s1, w0=w0, w1=w1)
            via = {
                "level": 1,
                "source_ids": list(source_ids),
                "stems": [stem],
                "source": "vocab",
                "fts": True,
            }
            prev = best.get(ev)
            if prev is not None and float(s0) <= float(prev["sim_q0"]):
                continue
            best[ev] = {
                "ev": ev,
                "score": float(s0),
                "anchored": float(s0),
                "level_score": level_score,
                "sim_q0": float(s0),
                "sim_q1": float(s1),
                "via": via,
                "generalized": True,
                "slot": "vocab",
            }
    ranked = sorted(best.values(), key=lambda h: (-h["sim_q0"], h["ev"]))
    placed = place_generalized(direct, ranked, max_slots=max_slots, top_n=top_n)
    added = [h for h in placed if h.get("generalized")]
    return placed, {
        "triggered": True,
        "added": [
            {"ev": h["ev"], "anchored": h.get("anchored"), "level_score": h.get("level_score"),
             "sim_q0": h.get("sim_q0"), "sim_q1": h.get("sim_q1"), "via": h.get("via")}
            for h in added
        ],
    }


def save_vocab(path, stems, matrix):
    parent = os.path.dirname(path or "")
    if not parent or not os.path.isdir(parent):
        return False
    tmp = path + ".tmp.npz"
    np.savez(
        tmp,
        stems=np.array([str(s) for s in stems], dtype=object),
        M=np.asarray(matrix, dtype=np.float32),
    )
    os.replace(tmp, path)
    return True


def load_vocab(path):
    z = np.load(path, allow_pickle=True)
    return {"stems": [str(s) for s in z["stems"]], "M": np.asarray(z["M"], dtype=np.float32)}


def event_query_vectors(path):
    """Q-row vector per event from an evec npz. Missing file -> {}."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        z = np.load(path, allow_pickle=True)
        ids = [str(x) for x in z["ids"]]
        M = np.asarray(z["M"], dtype=np.float32)
        own = np.asarray(z["own"], dtype=np.int64)
        kind = np.asarray(z["kind"] if "kind" in z.files else np.zeros(len(own)))
    except Exception:
        return {}
    out = {}
    for i, eid in enumerate(ids):
        rows = np.where(own == i)[0]
        if len(rows) == 0:
            continue
        qrows = [r for r in rows if int(kind[r]) == 0]
        use = int(qrows[0] if qrows else rows[0])
        out[eid] = M[use]
    return out


def _account_db(uid):
    from app.memory_v2 import db_path
    return db_path(uid) if uid else ""


def augment_fused(uid, message, search_as, fused, info=None):
    """Flag off, or no vocab file: return the fused list unchanged. Never raises.

    Opens the account db and the embedding model only when the flag is on and
    the vocab npz is already on disk.
    """
    info = dict(info or {})
    try:
        if not enabled():
            return fused, info
        path = vocab_path(uid)
        if not path or not os.path.isfile(path):
            return fused, info
        return _augment(uid, message, search_as, fused, info, path)
    except Exception:
        return fused, info


def _augment(uid, message, search_as, fused, info, path):
    vocab = load_vocab(path)
    direct = []
    for pair in fused or []:
        try:
            direct.append({"ev": str(pair[0]), "score": float(pair[1])})
        except (TypeError, ValueError, IndexError):
            continue
    qtext = " ".join(
        s for s in (str(message or "").strip(), str(search_as or "").strip()) if s and s != "-"
    )[:1000]
    ev_path = event_npz_path(uid)
    event_vecs = event_query_vectors(ev_path)
    q0 = info.get("vec")
    if q0 is None and qtext:
        from app import semantic as S
        q0 = np.asarray(S.embed([qtext])[0], dtype=np.float32)
    if q0 is not None and event_vecs and direct:
        judged = []
        for hit in direct:
            vec = event_vecs.get(hit["ev"])
            judged.append({"ev": hit["ev"], "score": cosine(vec, q0) if vec is not None else -1.0})
        weak = direct_is_weak(judged, weak_cos=weak_cos())
    else:
        weak = direct_is_weak(direct, weak_cos=None)
    if not weak:
        info["vocab"] = {"triggered": False, "added": []}
        return fused, info
    if q0 is None or not qtext:
        info["vocab"] = {"triggered": True, "added": []}
        return fused, info
    stems = rare_stems(qtext)
    if not stems:
        info["vocab"] = {"triggered": True, "added": []}
        return fused, info
    from app import semantic as S
    mat = np.asarray(S.embed(stems), dtype=np.float32)
    if mat.ndim == 1:
        mat = mat.reshape(1, -1)
    neighbours = top_neighbours(
        list(zip(stems, mat)), vocab["stems"], vocab["M"], k=NEIGHBOURS, min_cos=min_stem(),
    )
    events_by_stem = {}
    if neighbours:
        dbp = _account_db(uid)
        if dbp and os.path.isfile(dbp):
            conn = sqlite3.connect("file:%s?mode=ro" % dbp, uri=True, timeout=5)
            try:
                events_by_stem = fts_events(conn, [n[0] for n in neighbours])
            finally:
                conn.close()
    placed, meta = expand(
        direct, qtext, q0, vocab["stems"], vocab["M"], events_by_stem, event_vecs,
        neighbours=neighbours, assume_weak=True, min_q0=min_q0(), min_stem=min_stem(),
    )
    info["vocab"] = meta
    return [(h["ev"], h.get("score")) for h in placed], info
