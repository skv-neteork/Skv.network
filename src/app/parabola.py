"""GB-35 item 11b: level-1 parabola. SKV_PARABOLA defaults off.

No level 2 and no clusters. Two moves, both behind this flag:
a Rocchio step q1 = normalize(0.55*q0 + 0.45*mean of the top docs that
clear a minimum similarity), and the vocab neighbour step that already
lives in vocab_fallback. The gate opens only when the top-1 cosine is
below a threshold AND rare-word FTS has fewer than two hits. Expansion
stops when the query is denser than 3% of events or cos(q0, q1) is below
its minimum.

The descent score is 0.65*sim(q0)+0.25*sim(q1)+0.10*FTS. Mode "q0" ranks
by the cosine to the original query and does not add the level score.
Direct hits stay first, the direct top-1 stays put, at most two generalized
slots sit in the top 5, a hit below the minimum cosine to q0 is dropped,
and the via path keeps the level and the source hit ids. Nothing extra
when nothing passes. A one-off clinical question is down-weighted against
a profile or portfolio fact. Thresholds are parameters.
"""
from __future__ import annotations

import os
import re

import numpy as np

from app.stable_facts import cosine
from app.vocab_fallback import place_generalized

ALPHA = 0.55
BETA = 0.45
MIN_DOC = 0.45
MIN_Q1 = 0.70
MAX_DENSITY = 0.03
WEAK_COS = 0.50
MIN_RARE_FTS = 2
W0, W1, W_FTS = 0.65, 0.25, 0.10
MIN_Q0 = 0.40
TOP_DOCS = 5
MAX_SLOTS = 2
TOP_N = 5
CLINICAL_W = 0.5

_CLINICAL = re.compile(
    r"(?i)(гинеколог|терапевт|хирург|врач|клиник|симптом|диагноз|doctor|clinic|symptom)"
)


def enabled():
    return (os.environ.get("SKV_PARABOLA") or "").strip().lower() in ("1", "on", "true", "yes")


def _f(name, default):
    try:
        raw = os.environ.get(name)
        return float(default if raw is None or str(raw).strip() == "" else raw)
    except (TypeError, ValueError):
        return float(default)


def _norm(v):
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    if n == 0.0 or not np.isfinite(n):
        return np.zeros_like(v)
    return (v / np.float32(n)).astype(np.float32)


def rocchio_q1(q0, docs, alpha=ALPHA, beta=BETA, min_sim=MIN_DOC, k=TOP_DOCS):
    """normalize(alpha*q0 + beta*mean(top docs that pass min_sim)). None if none pass."""
    q0 = _norm(q0)
    ranked = []
    for doc in docs or []:
        d = np.asarray(doc, dtype=np.float32).reshape(-1)
        if d.shape != q0.shape:
            continue
        ranked.append((cosine(d, q0), d))
    ranked.sort(key=lambda item: -item[0])
    chosen = [d for sim, d in ranked[: max(1, int(k))] if sim >= float(min_sim)]
    if not chosen:
        return None
    mean = np.mean(np.vstack(chosen), axis=0).astype(np.float32)
    return _norm(float(alpha) * q0 + float(beta) * mean)


def gate_open(top1_cos, rare_fts, weak_cos=WEAK_COS, min_rare_fts=MIN_RARE_FTS):
    """Both conditions: a weak top-1 and fewer than min_rare_fts rare-word FTS hits."""
    try:
        top1 = float(top1_cos)
    except (TypeError, ValueError):
        top1 = 0.0
    try:
        rare = int(rare_fts)
    except (TypeError, ValueError):
        rare = 0
    return top1 < float(weak_cos) and rare < int(min_rare_fts)


def stop_reason(q0, q1, n_selected, n_events, min_q1=MIN_Q1, max_density=MAX_DENSITY):
    """Empty string means expand. Otherwise density, q1_far, or no_q1."""
    if q1 is None:
        return "no_q1"
    try:
        n_sel = float(n_selected or 0)
        n_all = float(n_events or 0)
    except (TypeError, ValueError):
        n_sel, n_all = 0.0, 0.0
    if n_all > 0 and (n_sel / n_all) > float(max_density):
        return "density"
    if cosine(q0, q1) < float(min_q1):
        return "q1_far"
    return ""


def descent_score(sim_q0, sim_q1, fts_norm=0.0, w0=W0, w1=W1, w_fts=W_FTS):
    return float(w0) * float(sim_q0) + float(w1) * float(sim_q1) + float(w_fts) * float(fts_norm)


def profile_weight(cand, clinical_w=CLINICAL_W):
    """Profile and portfolio facts stay at 1. A one-off clinical question is scaled down."""
    kind = str((cand or {}).get("kind") or (cand or {}).get("source") or "")
    if kind in ("profile", "portfolio", "person"):
        return 1.0
    text = str((cand or {}).get("text") or "")
    if "?" in text and _CLINICAL.search(text):
        return float(clinical_w)
    return 1.0


def _rank_key(cand, mode, w0, w1, w_fts, clinical_w):
    s0 = float(cand.get("sim_q0") or 0)
    if mode == "q0":
        base = s0
    else:
        base = descent_score(s0, cand.get("sim_q1") or 0, cand.get("fts") or 0, w0=w0, w1=w1, w_fts=w_fts)
    return base * profile_weight(cand, clinical_w=clinical_w)


def order_candidates(cands, mode="blend", min_q0=MIN_Q0, w0=W0, w1=W1, w_fts=W_FTS, clinical_w=CLINICAL_W):
    """Drop hits below min_q0. blend uses the descent score. q0 uses the original cosine only."""
    kept = []
    for cand in cands or []:
        if not isinstance(cand, dict) or not cand.get("ev"):
            continue
        try:
            s0 = float(cand.get("sim_q0") or 0)
        except (TypeError, ValueError):
            continue
        if s0 < float(min_q0):
            continue
        item = dict(cand)
        item["sim_q0"] = s0
        kept.append(item)
    kept.sort(key=lambda c: (-_rank_key(c, mode, w0, w1, w_fts, clinical_w), str(c.get("ev"))))
    return kept


def apply_level1(direct, q0, doc_vecs, candidates, n_events=0, rare_fts=0, top1_cos=None,
                 mode="blend", alpha=ALPHA, beta=BETA, min_doc=MIN_DOC, min_q1=MIN_Q1,
                 max_density=MAX_DENSITY, weak_cos=WEAK_COS, min_rare_fts=MIN_RARE_FTS,
                 w0=W0, w1=W1, w_fts=W_FTS, min_q0=MIN_Q0, clinical_w=CLINICAL_W,
                 max_slots=MAX_SLOTS, top_n=TOP_N):
    """Level-1 expansion. Gate or stop or an empty pass returns the direct hits unchanged."""
    direct = [dict(h) for h in (direct or []) if isinstance(h, dict)]
    if top1_cos is None:
        top1_cos = direct[0].get("sim_q0", direct[0].get("score")) if direct else 0.0
    if not gate_open(top1_cos, rare_fts, weak_cos=weak_cos, min_rare_fts=min_rare_fts):
        return direct, {"triggered": False, "added": [], "stop": "", "modes": {}}
    q1 = rocchio_q1(q0, doc_vecs, alpha=alpha, beta=beta, min_sim=min_doc)
    why = stop_reason(q0, q1, len(candidates or []), n_events, min_q1=min_q1, max_density=max_density)
    if why:
        return direct, {"triggered": True, "added": [], "stop": why, "modes": {}}
    source_ids = [str(h.get("ev")) for h in direct if h.get("ev")]
    scored = []
    for cand in candidates or []:
        if not isinstance(cand, dict) or cand.get("vec") is None:
            continue
        s0 = cosine(cand["vec"], q0)
        s1 = cosine(cand["vec"], q1)
        item = dict(cand)
        item["sim_q0"] = float(s0)
        item["sim_q1"] = float(s1)
        item["level_score"] = descent_score(s0, s1, cand.get("fts") or 0, w0=w0, w1=w1, w_fts=w_fts)
        item["via"] = {"level": 1, "source_ids": list(source_ids), "source": "rocchio"}
        item["generalized"] = True
        item["slot"] = "parabola"
        scored.append(item)
    modes = {}
    for name in ("blend", "q0"):
        ordered = order_candidates(
            scored, mode=name, min_q0=min_q0, w0=w0, w1=w1, w_fts=w_fts, clinical_w=clinical_w,
        )
        modes[name] = [h["ev"] for h in ordered]
    chosen = order_candidates(
        scored, mode=mode, min_q0=min_q0, w0=w0, w1=w1, w_fts=w_fts, clinical_w=clinical_w,
    )
    extras = []
    for h in chosen:
        row = dict(h)
        row["anchored"] = h["sim_q0"]
        row["score"] = _rank_key(h, mode, w0, w1, w_fts, clinical_w)
        extras.append(row)
    if not extras:
        return direct, {"triggered": True, "added": [], "stop": "", "modes": modes}
    placed = place_generalized(direct, extras, max_slots=max_slots, top_n=top_n)
    added = [h for h in placed if h.get("generalized")]
    return placed, {
        "triggered": True,
        "stop": "",
        "added": [
            {"ev": h["ev"], "sim_q0": h.get("sim_q0"), "sim_q1": h.get("sim_q1"),
             "level_score": h.get("level_score"), "via": h.get("via")}
            for h in added
        ],
        "modes": modes,
    }


def augment_fused(uid, message, search_as, fused, info=None):
    """Flag off, or no event npz: return the fused list unchanged. Never raises."""
    info = dict(info or {})
    try:
        if not enabled():
            return fused, info
        from app.vocab_fallback import event_npz_path, event_query_vectors
        path = event_npz_path(uid)
        if not path or not os.path.isfile(path):
            return fused, info
        return _augment(uid, message, search_as, fused, info, event_query_vectors(path))
    except Exception:
        return fused, info


def _augment(uid, message, search_as, fused, info, vecs):
    if not vecs:
        return fused, info
    q0 = info.get("vec")
    if q0 is None:
        text = " ".join(
            s for s in (str(message or "").strip(), str(search_as or "").strip()) if s and s != "-"
        )[:1000]
        if not text:
            return fused, info
        from app import semantic as S
        q0 = np.asarray(S.embed([text])[0], dtype=np.float32)
    direct = []
    for pair in fused or []:
        try:
            ev = str(pair[0])
            direct.append({"ev": ev, "score": float(pair[1]), "vec": vecs.get(ev)})
        except (TypeError, ValueError, IndexError):
            continue
    if not direct or direct[0].get("vec") is None:
        info["parabola"] = {"triggered": False, "added": [], "stop": ""}
        return fused, info
    top1 = cosine(direct[0]["vec"], q0)
    rare = info.get("rare_fts") or 0
    if not gate_open(top1, rare, weak_cos=_f("SKV_PARABOLA_WEAK", WEAK_COS)):
        info["parabola"] = {"triggered": False, "added": [], "stop": ""}
        return fused, info
    doc_vecs = [h["vec"] for h in direct[:TOP_DOCS] if h.get("vec") is not None]
    have = {h["ev"] for h in direct}
    cap = int(_f("SKV_PARABOLA_CAP", 400))
    candidates = []
    for ev, vec in vecs.items():
        if ev in have:
            continue
        candidates.append({"ev": ev, "vec": vec, "fts": 0.0, "kind": "event"})
        if len(candidates) >= cap:
            break
    placed, meta = apply_level1(
        direct, q0, doc_vecs, candidates, n_events=len(vecs), rare_fts=rare, top1_cos=top1,
        mode=(os.environ.get("SKV_PARABOLA_MODE") or "blend").strip().lower(),
        alpha=_f("SKV_PARABOLA_ALPHA", ALPHA), beta=_f("SKV_PARABOLA_BETA", BETA),
        min_doc=_f("SKV_PARABOLA_MIN_DOC", MIN_DOC), min_q1=_f("SKV_PARABOLA_MIN_Q1", MIN_Q1),
        max_density=_f("SKV_PARABOLA_DENSITY", MAX_DENSITY),
        w0=_f("SKV_PARABOLA_W0", W0), w1=_f("SKV_PARABOLA_W1", W1), w_fts=_f("SKV_PARABOLA_WFTS", W_FTS),
        min_q0=_f("SKV_PARABOLA_MIN_Q0", MIN_Q0),
    )
    info["parabola"] = meta
    return [(h["ev"], h.get("score")) for h in placed], info
