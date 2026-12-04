"""GB-33 step 1 (flag SKV_EVEC): per-event vectors, brute-force numpy.

The hnsw index of the lazy vectorizer gives one vector to a WINDOW of turns, so an event's
vector often does not match its own text (mini-brain event: cos 0.59 to itself). Here every
event gets its own vectors: one for the user line (Q) and up to 3 for the agent answer (A, 450-char
parts). Query score = max over the event's vectors. Matrix lives in /data/skv/evec/<acct>.npz
(float16, answer rows scaled by 0.92 at load, ~15k x 384 = ~11 MB for 5k events) and is scanned with one matmul (~3-5 ms).
Events not in the matrix (newer than the last build) fall back to the hnsw hits.
"""
import os, re, threading, time
import numpy as np

DIR = "/data/skv/evec"
A_PART, A_MAX = 450, 1350
_cache = {}
_lock = threading.Lock()


def enabled():
    return (os.environ.get("SKV_EVEC") or "").strip().lower() in ("1", "on", "true", "yes")


def path(acct):
    return os.path.join(DIR, acct + ".npz")


def load(acct):
    p = path(acct)
    if not os.path.exists(p):
        return None
    m = os.path.getmtime(p)
    with _lock:
        e = _cache.get(acct)
        if e and e["m"] == m:
            return e
        z = np.load(p, allow_pickle=True)
        ids = [str(x) for x in z["ids"]]
        M = z["M"].astype(np.float32)
        if "kind" in z.files:   # Google ref: S = max(s_q, 0.92 * s_a) -> answer rows scaled once at load
            aw = float(os.environ.get("SKV_CORE_A_W") or 0.92)
            M[z["kind"] == 1] *= aw
        e = {"m": m, "ids": ids, "set": set(ids), "M": M, "own": z["own"].astype(np.int64)}
        _cache[acct] = e
        return e


def search(acct, vec, k=20):
    """[(event_id, max cosine)] or None when there is no matrix for this account."""
    e = load(acct)
    if e is None or not e["ids"]:
        return None
    s = e["M"] @ np.asarray(vec, dtype=np.float32)
    best = np.full(len(e["ids"]), -1.0, dtype=np.float32)
    np.maximum.at(best, e["own"], s)
    k = max(1, min(int(k), len(best)))
    idx = np.argpartition(-best, k - 1)[:k]
    idx = idx[np.argsort(-best[idx])]
    return [(e["ids"][i], float(best[i])) for i in idx]


def merge(ev_hits, hnsw_hits, acct, k):
    """Keep hnsw hits only for events the matrix does not have yet (fresh turns)."""
    e = _cache.get(acct)
    have = e["set"] if e else set()
    out = list(ev_hits or []) + [(i, s) for i, s in (hnsw_hits or []) if i not in have]
    out.sort(key=lambda x: -x[1])
    return out[:k]


def split(raw):
    m = re.match(r"\s*Q:\s*(.*?)\n\s*A:\s*(.*)$", raw or "", re.S)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return (raw or "").strip(), ""


def parts(raw):
    q, a = split(raw)
    out = [q[:600] or (raw or "")[:600]]
    a = re.sub(r"\s+", " ", a)
    for j in range(0, min(len(a), A_MAX), A_PART):
        p = a[j:j + A_PART].strip()
        if len(p) >= 20:
            out.append(p)
    return out


def build(acct, db_path, threads=1, batch=64, pause=0.5, out_path=None):
    """Full rebuild for one account (read-only DB). Heavy: run alone, capped, off the API process."""
    import sqlite3
    from app import semantic as S
    ro = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    rows = ro.execute("SELECT event_id, raw_dialogue FROM event_metadata WHERE raw_dialogue IS NOT NULL AND raw_dialogue != '' "
                      "AND raw_dialogue NOT LIKE '[archived]%' ORDER BY rowid").fetchall()
    ro.close()
    texts, own, kind = [], [], []
    for i, (_e, raw) in enumerate(rows):
        for j, t in enumerate(parts(raw)):
            texts.append(t); own.append(i); kind.append(0 if j == 0 else 1)
    vecs = []
    for b in range(0, len(texts), batch):
        vecs.append(S.embed(texts[b:b + batch], threads=threads, batch_size=16))
        time.sleep(pause)
    M = np.vstack(vecs).astype(np.float16) if vecs else np.zeros((0, 384), np.float16)
    dst = out_path or path(acct)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".tmp.npz"
    np.savez(tmp, ids=np.array([r[0] for r in rows], dtype=object), M=M, own=np.array(own, dtype=np.int32), kind=np.array(kind, dtype=np.int8))
    os.replace(tmp, dst)
    return {"events": len(rows), "vectors": len(texts)}


def _meanvec_on():
    """SKV_MEANVEC defaults off. Only an explicit on-value enables All-but-the-Top."""
    return (os.environ.get("SKV_MEANVEC") or "").strip().lower() in ("1", "on", "true", "yes")


def _center_matrix(M):
    """mu = mean(M); rows are L2(M - mu). Zero rows stay zero. Empty M is unchanged."""
    M = np.asarray(M, dtype=np.float32)
    if M.ndim != 2 or M.shape[0] == 0:
        dim = int(M.shape[1]) if getattr(M, "ndim", 0) == 2 else 0
        return M, np.zeros((dim,), dtype=np.float32)
    mu = np.mean(M, axis=0).astype(np.float32)
    mu = np.where(np.isfinite(mu), mu, np.float32(0)).astype(np.float32)
    C = (M - mu).astype(np.float32)
    norms = np.linalg.norm(C, axis=1)
    safe = np.where((norms > 0) & np.isfinite(norms), norms, np.float32(1)).astype(np.float32)
    C = C / safe[:, None]
    C = np.where(np.isfinite(C), C, np.float32(0)).astype(np.float32)
    return C, mu


def _center_query(q, mu):
    v = np.asarray(q, dtype=np.float32).reshape(-1) - np.asarray(mu, dtype=np.float32).reshape(-1)
    nrm = float(np.linalg.norm(v))
    if not np.isfinite(nrm) or nrm == 0.0:
        return np.zeros_like(v)
    return (v / np.float32(nrm)).astype(np.float32)


def _store_mean(e):
    """Precompute mu and the centered matrix on the cache entry. Leaves raw M in place."""
    if not isinstance(e, dict) or e.get("mu") is not None and "M_mean" in e:
        return e
    C, mu = _center_matrix(e.get("M"))
    e["M_mean"] = C
    e["mu"] = mu
    return e


def _load_path(p):
    m = os.path.getmtime(p)
    with _lock:
        e = _cache.get(p)
        if e and e["m"] == m:
            if _meanvec_on() and "M_mean" not in e:
                try:
                    _store_mean(e)
                except Exception:
                    pass
            return e
        z = np.load(p, allow_pickle=True)
        kind = z["kind"] if "kind" in z.files else np.zeros(len(z["own"]), np.int8)
        e = {"m": m, "ids": [str(x) for x in z["ids"]], "M": z["M"].astype(np.float32),
             "own": z["own"].astype(np.int64), "kind": kind}
        if _meanvec_on():
            try:
                _store_mean(e)
            except Exception:
                pass
        _cache[p] = e
        return e


def search_qa(p, vec, k=40, a_w=0.92):
    """[(event_id, s_q, s_a, s_vec)] with s_vec = max(s_q, a_w * s_a); raw cosines, unscaled.

    SKV_MEANVEC=1 subtracts the matrix mean and L2-normalizes rows and the query.
    The flag is off unless set. A failure in that path falls back to the raw matrix.
    """
    e = _load_path(p) if p else None
    if e is None or not e["ids"]:
        return None
    M = e["M"]
    q = np.asarray(vec, dtype=np.float32)
    if _meanvec_on():
        try:
            _store_mean(e)
            if e.get("mu") is not None and e.get("M_mean") is not None:
                M = e["M_mean"]
                q = _center_query(q, e["mu"])
        except Exception:
            M = e["M"]
            q = np.asarray(vec, dtype=np.float32)
    s = M @ q
    n = len(e["ids"])
    sq = np.full(n, -1.0, np.float32)
    sa = np.full(n, -1.0, np.float32)
    isq = e["kind"] == 0
    np.maximum.at(sq, e["own"][isq], s[isq])
    np.maximum.at(sa, e["own"][~isq], s[~isq])
    sv = np.maximum(sq, a_w * sa)
    k = max(1, min(int(k), n))
    idx = np.argpartition(-sv, k - 1)[:k]
    idx = idx[np.argsort(-sv[idx])]
    return [(e["ids"][i], float(sq[i]), (float(sa[i]) if sa[i] > -1 else None), float(sv[i])) for i in idx]


def append_new(acct, db_path, embed=None, max_events=200):
    """Append events that are not in the npz yet. Missing file or nothing new is a no-op.

    Writes acct.npz via a temp file and os.replace. Drops the cache for this account.
    An embed failure leaves the file untouched. Never raises.
    """
    try:
        dst = path(acct)
        if not dst or not os.path.isfile(dst):
            return {"appended": 0}
        z = np.load(dst, allow_pickle=True)
        ids = [str(x) for x in z["ids"]]
        have = set(ids)
        M = np.asarray(z["M"])
        own = np.asarray(z["own"])
        kind = np.asarray(z["kind"]) if "kind" in z.files else np.zeros(len(own), np.int8)
        import sqlite3
        ro = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            rows = ro.execute(
                "SELECT event_id, raw_dialogue FROM event_metadata "
                "WHERE raw_dialogue IS NOT NULL AND raw_dialogue != '' "
                "AND raw_dialogue NOT LIKE '[archived]%' ORDER BY rowid"
            ).fetchall()
        finally:
            ro.close()
        new = [(str(e), raw) for e, raw in rows if str(e) not in have]
        if max_events:
            new = new[: int(max_events)]
        if not new:
            return {"appended": 0}
        texts, own_new, kind_new = [], [], []
        base = len(ids)
        for i, (_e, raw) in enumerate(new):
            for j, t in enumerate(parts(raw or "")):
                texts.append(t)
                own_new.append(base + i)
                kind_new.append(0 if j == 0 else 1)
        if not texts:
            return {"appended": 0}
        fn = embed
        if fn is None:
            from app import semantic as S
            fn = S.embed
        try:
            vecs = fn(texts)
        except Exception:
            return {"appended": 0, "error": "embed"}
        V = np.asarray(vecs, dtype=np.float32)
        if V.ndim != 2 or V.shape[0] != len(texts):
            return {"appended": 0, "error": "embed"}
        M2 = np.vstack([np.asarray(M, dtype=np.float32), V]).astype(np.float16)
        ids2 = np.array(ids + [e for e, _r in new], dtype=object)
        own2 = np.concatenate([np.asarray(own, dtype=np.int32).reshape(-1), np.asarray(own_new, dtype=np.int32)])
        kind2 = np.concatenate([np.asarray(kind, dtype=np.int8).reshape(-1), np.asarray(kind_new, dtype=np.int8)])
        tmp = dst + ".tmp.npz"
        np.savez(tmp, ids=ids2, M=M2, own=own2, kind=kind2)
        os.replace(tmp, dst)
        with _lock:
            _cache.pop(acct, None)
            _cache.pop(dst, None)
        return {"appended": len(new)}
    except Exception:
        return {"appended": 0}
