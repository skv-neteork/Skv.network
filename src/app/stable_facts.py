"""GB-35 item 11a: stable-fact scan. SKV_STABLE_FACTS defaults off.

Reads active profile_rows and, when the table is already there, active
portfolio_rows. Does not create a profile_facts table and does not write the
account database. Vectors are cached lazily in a npz next to the evec files.
A missing cache directory is not created.

The cosine threshold is SKV_STABLE_MIN_COS (default 0.66). At most two hits
go in a slot after the direct facts. select_facts keeps rows marked stable.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3

import numpy as np

MIN_COS = 0.66
MAX_SLOTS = 2


def enabled():
    return (os.environ.get("SKV_STABLE_FACTS") or "").strip().lower() in ("1", "on", "true", "yes")


def min_cos():
    try:
        return float(os.environ.get("SKV_STABLE_MIN_COS") or MIN_COS)
    except (TypeError, ValueError):
        return MIN_COS


def _acct(uid):
    from app.account_ids import account_name
    return account_name(uid) or "acct"


def cache_path(uid, directory=None):
    base = directory or os.environ.get("SKV_STABLE_VEC_DIR") or "/data/skv/evec"
    return os.path.join(base, _acct(uid) + ".stable.npz")


def text_hash(text):
    return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:16]


def cosine(a, b):
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    b = np.asarray(b, dtype=np.float32).reshape(-1)
    if a.shape != b.shape or a.size == 0:
        return 0.0
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0 or not np.isfinite(na) or not np.isfinite(nb):
        return 0.0
    c = float(np.dot(a, b) / (na * nb))
    return c if np.isfinite(c) else 0.0


def load_fact_rows(conn):
    """Active profile rows, plus active portfolio rows when that table exists.

    Read-only. A missing table is an empty list. No CREATE.
    """
    rows = []
    if conn is None:
        return rows
    try:
        cur = conn.execute(
            "SELECT id, kind, text FROM profile_rows WHERE status='active'"
        )
        for rid, kind, text in cur:
            t = " ".join(str(text or "").split()).strip()
            if rid and t:
                rows.append({"id": str(rid), "kind": str(kind or "profile"), "text": t, "source": "profile"})
    except sqlite3.Error:
        pass
    try:
        cur = conn.execute(
            "SELECT id, field, text FROM portfolio_rows WHERE status='active'"
        )
        for rid, field, text in cur:
            t = " ".join(str(text or "").split()).strip()
            if rid and t:
                rows.append({"id": str(rid), "kind": str(field or "portfolio"), "text": t, "source": "portfolio"})
    except sqlite3.Error:
        pass
    return rows


def _read_cache(path):
    if not path or not os.path.isfile(path):
        return {}
    try:
        z = np.load(path, allow_pickle=True)
        ids = [str(x) for x in z["ids"]]
        hashes = [str(x) for x in z["hashes"]]
        M = np.asarray(z["M"], dtype=np.float32)
    except Exception:
        return {}
    out = {}
    for i, rid in enumerate(ids):
        if i < len(hashes) and i < M.shape[0]:
            out[rid] = (hashes[i], M[i])
    return out


def _write_cache(path, rows, vecs):
    parent = os.path.dirname(path or "")
    if not parent or not os.path.isdir(parent):
        return False
    ids, hashes, mats = [], [], []
    for row, vec in zip(rows, vecs):
        if vec is None:
            continue
        ids.append(row["id"])
        hashes.append(text_hash(row["text"]))
        mats.append(np.asarray(vec, dtype=np.float32).reshape(-1))
    if not ids:
        return False
    tmp = path + ".tmp.npz"
    np.savez(
        tmp,
        ids=np.array(ids, dtype=object),
        hashes=np.array(hashes, dtype=object),
        M=np.vstack(mats).astype(np.float32),
    )
    os.replace(tmp, path)
    return True


def sync_vectors(rows, embed, cache_path=None):
    """Embed only rows whose text hash is missing. Returns (vectors, n_new).

    Does not create a missing directory. embed is a callable, never the live model
    unless the caller passes one.
    """
    rows = list(rows or [])
    old = _read_cache(cache_path)
    vecs = [None] * len(rows)
    todo = []
    for i, row in enumerate(rows):
        prev = old.get(row["id"])
        h = text_hash(row["text"])
        if prev and prev[0] == h:
            vecs[i] = np.asarray(prev[1], dtype=np.float32).reshape(-1)
        else:
            todo.append(i)
    if todo:
        got = embed([rows[i]["text"] for i in todo])
        arr = np.asarray(got, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        for j, i in enumerate(todo):
            vecs[i] = arr[j]
    if cache_path:
        _write_cache(cache_path, rows, vecs)
    return vecs, len(todo)


def scan(qvec, rows, vecs, min_cos=None, limit=MAX_SLOTS):
    """Top hits at or above min_cos. Nothing below the threshold is returned."""
    floor = MIN_COS if min_cos is None else float(min_cos)
    scored = []
    for row, vec in zip(rows or [], vecs or []):
        if vec is None or not row:
            continue
        c = cosine(vec, qvec)
        if c >= floor:
            scored.append((c, row))
    scored.sort(key=lambda item: (-item[0], str(item[1].get("id") or "")))
    out = []
    for c, row in scored[: max(0, int(limit))]:
        out.append({
            "ev": row["id"],
            "fact": row["text"],
            "score": float(c),
            "anchored": float(c),
            "stable": True,
            "slot": "stable",
            "kind": row.get("kind") or "",
            "source": row.get("source") or "profile",
        })
    return out


def place_stable(direct, stable, limit=MAX_SLOTS):
    """Append up to `limit` stable hits after the direct facts. Direct order stays."""
    direct = [f for f in (direct or []) if isinstance(f, dict)]
    have = set()
    for f in direct:
        ev = str(f.get("ev") or "")
        if ev:
            have.add(ev)
            have.add(ev.split("::")[-1])
    extra = []
    for f in stable or []:
        if not isinstance(f, dict):
            continue
        ev = str(f.get("ev") or "")
        tail = ev.split("::")[-1] if ev else ""
        if not ev or ev in have or tail in have:
            continue
        item = dict(f)
        item["stable"] = True
        item["slot"] = "stable"
        extra.append(item)
        have.add(ev)
        if tail:
            have.add(tail)
        if len(extra) >= int(limit):
            break
    if direct and extra:
        try:
            floor = min(float(f.get("score") or 0) for f in direct)
        except (TypeError, ValueError):
            floor = 0.0
        for i, item in enumerate(extra):
            item["anchored"] = item.get("anchored", item.get("score"))
            item["score"] = floor - 0.001 * (i + 1)
    return list(direct) + extra


def query_text(message, search_as):
    parts = []
    for raw in (message, search_as):
        s = str(raw or "").strip()
        if s and s != "-":
            parts.append(s)
    return " ".join(parts)[:1000]


def attach_facts(facts, message, search_as, user, embed=None, conn=None, cache_path=None, min_cos=None, limit=MAX_SLOTS):
    """Flag off: return facts and do not embed or open a database.

    Flag on: scan active rows and append the slot. Any failure returns the
    original facts.
    """
    original = list(facts or [])
    try:
        if not enabled():
            return original
        return _attach(original, message, search_as, user, embed, conn, cache_path, min_cos, limit)
    except Exception:
        return original


def _attach(facts, message, search_as, user, embed, conn, cache_path, min_cos, limit):
    own = None
    if conn is None:
        if not user:
            return facts
        from app.memory_v2 import db_path
        path = db_path(user)
        if not path or not os.path.isfile(path):
            return facts
        own = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        conn = own
    try:
        rows = load_fact_rows(conn)
    finally:
        if own is not None:
            own.close()
    if not rows:
        return facts
    text = query_text(message, search_as)
    if not text:
        return facts
    if embed is None:
        from app import semantic as S
        embed = S.embed
    if cache_path is None and user:
        cache_path = cache_path_for(user)
    vecs, _n = sync_vectors(rows, embed, cache_path)
    q = np.asarray(embed([text])[0], dtype=np.float32)
    floor = MIN_COS if min_cos is None else float(min_cos)
    if min_cos is None:
        try:
            raw = os.environ.get("SKV_STABLE_MIN_COS")
            if raw is not None and str(raw).strip() != "":
                floor = float(raw)
        except (TypeError, ValueError):
            floor = MIN_COS
    hits = scan(q, rows, vecs, min_cos=floor, limit=limit)
    return place_stable(facts, hits, limit=limit)


def cache_path_for(user):
    return cache_path(user)
