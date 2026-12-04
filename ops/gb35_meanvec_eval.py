"""GB-35 All-but-the-Top mean subtraction eval.

Does not load the embedding model and does not write the database.
Query vectors are rows already stored in the npz (or a caller-supplied list).

  python ops/gb35_meanvec_eval.py --npz COPY.npz [--db COPY.db] [--limit N]

--db is opened read-only (file:...?mode=ro) and only counted. Missing npz,
an empty matrix, or a zero-norm row is reported and does not raise.
Prints Recall@40, Hit@5 and MRR@5 for the raw matrix and for mean subtraction.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

import numpy as np


def center_matrix(M):
    """mu = mean(M, axis=0); M' = normalize(M - mu). Zero rows stay zero."""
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


def center_query(q, mu):
    v = np.asarray(q, dtype=np.float32).reshape(-1) - np.asarray(mu, dtype=np.float32).reshape(-1)
    nrm = float(np.linalg.norm(v))
    if not np.isfinite(nrm) or nrm == 0.0:
        return np.zeros_like(v)
    return (v / np.float32(nrm)).astype(np.float32)


def event_scores(M, own, kind, q, a_w=0.92, mask_rows=None):
    """Per-event s_vec = max(s_q, a_w * s_a), same contract as evec.search_qa."""
    s = np.asarray(M, dtype=np.float32) @ np.asarray(q, dtype=np.float32).reshape(-1)
    if mask_rows:
        s = s.copy()
        for i in mask_rows:
            if 0 <= int(i) < s.shape[0]:
                s[int(i)] = np.float32(-1e9)
    n = int(own.max()) + 1 if len(own) else 0
    sq = np.full(n, -1.0, np.float32)
    sa = np.full(n, -1.0, np.float32)
    isq = np.asarray(kind) == 0
    if isq.any():
        np.maximum.at(sq, own[isq], s[isq])
    if (~isq).any():
        np.maximum.at(sa, own[~isq], s[~isq])
    return np.maximum(sq, np.float32(a_w) * sa)


def metrics_one(ranked_ids, relevant, k_recall=40, k_hit=5):
    rel = [str(x) for x in (relevant or []) if str(x)]
    if not rel:
        return 0.0, 0.0, 0.0
    pos = {str(eid): i + 1 for i, eid in enumerate(ranked_ids)}
    found = sum(1 for r in rel if pos.get(r, 10 ** 9) <= k_recall)
    recall = found / float(len(rel))
    best = min(pos.get(r, 10 ** 9) for r in rel)
    hit = 1.0 if best <= k_hit else 0.0
    mrr = (1.0 / best) if best <= k_hit else 0.0
    return recall, hit, mrr


def mean_metrics(rows):
    if not rows:
        return {"n": 0, "recall@40": None, "hit@5": None, "mrr@5": None}
    r = sum(x[0] for x in rows) / len(rows)
    h = sum(x[1] for x in rows) / len(rows)
    m = sum(x[2] for x in rows) / len(rows)
    return {"n": len(rows), "recall@40": r, "hit@5": h, "mrr@5": m}


def _rank(ids, scores, k):
    n = len(scores)
    if n == 0:
        return []
    k = max(1, min(int(k), n))
    idx = np.argpartition(-scores, k - 1)[:k]
    idx = idx[np.argsort(-scores[idx])]
    return [ids[int(i)] for i in idx]


def evaluate(ids, M, own, kind, a_w=0.92, limit=0):
    """Each Q row is a query. That row is masked. Relevant id is its event.

    Events with no second row are skipped (masking the only row cannot hit).
    """
    ids = [str(x) for x in ids]
    M = np.asarray(M, dtype=np.float32)
    own = np.asarray(own, dtype=np.int64)
    kind = np.asarray(kind, dtype=np.int8)
    if M.ndim != 2 or M.shape[0] == 0 or len(ids) == 0 or len(own) != M.shape[0]:
        return mean_metrics([]), mean_metrics([])
    Mc, mu = center_matrix(M)
    base_rows, mean_rows = [], []
    n_q = 0
    for r in range(M.shape[0]):
        if int(kind[r]) != 0:
            continue
        ev = int(own[r])
        if ev < 0 or ev >= len(ids):
            continue
        siblings = np.where(own == ev)[0]
        if len(siblings) < 2:
            continue
        q = M[r]
        if float(np.linalg.norm(q)) == 0.0:
            continue
        n_q += 1
        if limit and n_q > int(limit):
            break
        sb = event_scores(M, own, kind, q, a_w=a_w, mask_rows=[r])
        sm = event_scores(Mc, own, kind, center_query(q, mu), a_w=a_w, mask_rows=[r])
        rel = [ids[ev]]
        base_rows.append(metrics_one(_rank(ids, sb, 40), rel))
        mean_rows.append(metrics_one(_rank(ids, sm, 40), rel))
    return mean_metrics(base_rows), mean_metrics(mean_rows)


def count_ids_ro(db_path, ids):
    """How many npz ids are in event_metadata. Read-only. Never writes."""
    uri = "file:%s?mode=ro" % db_path
    con = sqlite3.connect(uri, uri=True)
    try:
        present = 0
        chunk = 400
        for i in range(0, len(ids), chunk):
            part = [str(x) for x in ids[i:i + chunk]]
            if not part:
                continue
            marks = ",".join("?" * len(part))
            row = con.execute(
                "SELECT COUNT(*) FROM event_metadata WHERE event_id IN (%s)" % marks, part
            ).fetchone()
            present += int(row[0] or 0)
        return present
    finally:
        con.close()


def _fmt(name, m):
    if not m.get("n"):
        return "%s n=0 Recall@40=nan Hit@5=nan MRR@5=nan" % name
    return "%s n=%d Recall@40=%.4f Hit@5=%.4f MRR@5=%.4f" % (
        name, m["n"], m["recall@40"], m["hit@5"], m["mrr@5"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="Recall@40 Hit@5 MRR@5 for mean-vector search")
    ap.add_argument("--npz", required=True)
    ap.add_argument("--db", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--a-w", type=float, default=0.92)
    args = ap.parse_args(argv)
    if not args.npz or not os.path.isfile(args.npz):
        print("missing npz: %s" % args.npz)
        return 2
    try:
        z = np.load(args.npz, allow_pickle=True)
        ids = [str(x) for x in z["ids"]]
        M = z["M"].astype(np.float32)
        own = z["own"]
        kind = z["kind"] if "kind" in z.files else np.zeros(len(own), np.int8)
    except Exception as exc:
        print("npz unreadable: %s" % type(exc).__name__)
        return 2
    if args.db:
        if not os.path.isfile(args.db):
            print("missing db copy: %s" % args.db)
            return 2
        try:
            n = count_ids_ro(args.db, ids)
            print("db_copy read_only ids_present=%d npz_ids=%d" % (n, len(ids)))
        except Exception as exc:
            print("db_copy unreadable: %s" % type(exc).__name__)
            return 2
    if M.ndim != 2 or M.shape[0] == 0 or not ids:
        print("empty matrix")
        print(_fmt("baseline", mean_metrics([])))
        print(_fmt("meanvec", mean_metrics([])))
        return 0
    base, mean = evaluate(ids, M, own, kind, a_w=args.a_w, limit=args.limit)
    print(_fmt("baseline", base))
    print(_fmt("meanvec", mean))
    return 0


if __name__ == "__main__":
    sys.exit(main())
