"""B10 mini-lens pack: one search core for memory_search, turn facts, and /memory follow-up.

Pipeline: retrieve wide (vector ~80, FTS ~80, name-exact ~40) -> wrrf -> top 50 -> top 20
-> diversity (max 2 per episode, max 3 per day unless the query is date-specific) -> top N.
Each hit: centre verbatim (cap ~400 tokens) + neighbours +-1 (widen to +-2 when short)
+ covering L1 + L2 + ev ids + absolute date + match_reason.
Budget default 3000 tokens; N = floor(budget/600) clamped 3..10.
Never silent-cut: truncated flag + hint to memory_search(focus_event_id=...).
"""
import json, os, re, sqlite3, time
from datetime import datetime, timedelta

from app.memory_v2 import config as _mcfg, db_path, est_tokens, clip as _clip
from app import search_line as _ln

CAP_CENTRE = 400
TOK_PER_HIT = 600
CENTRES_DEFAULT = 5
_QUOTE = re.compile(r"цитир|цитат|\bquot(?:e|ing|ed)\b|старый ответ", re.I)
BUDGET_DEFAULT = 3000
BUDGET_CAP = 12000


def budget_of(n=None, cfg=None):
    cfg = cfg or _mcfg()
    b = int((cfg.get("budgets") or {}).get("search_pack", BUDGET_DEFAULT) or BUDGET_DEFAULT)
    cap = int((cfg.get("caps") or {}).get("search_pack", BUDGET_CAP) or BUDGET_CAP)
    if n is not None:
        try:
            b = int(n)
        except Exception:
            pass
    return max(600, min(cap, b))


def n_hits(budget):
    return max(3, min(10, int(budget) // TOK_PER_HIT))


def follow_next(query, hits, offset=0, total=None, reliable=True, focus_event_id=""):
    """Ready-to-call next step. Follow-ups stay on memory_search; recall_later only if that fails."""
    q = json.dumps(query or "", ensure_ascii=False)
    if not hits:
        return "nothing found: memory_recall_later(query=%s)" % q
    pick = 0
    for i, h in enumerate(hits):
        if h.get("truncated") or ((h.get("centre") or {}).get("truncated")):
            pick = i
            break
    ev = (hits[pick].get("ev") or _ev(hits[pick].get("event_id")))
    num = int(offset or 0) + pick + 1
    parts = ["more around #%d: memory_search(focus_event_id=%s)" % (num, ev)]
    if query and total is not None and int(offset or 0) + len(hits) < int(total):
        parts.append("more results: memory_search(query=%s, offset=%d)" % (q, int(offset or 0) + len(hits)))
    if not reliable:
        parts.append("nothing found: memory_recall_later(query=%s)" % q)
    return "; ".join(parts)


# ---------- relative dates (basic) ----------
_HARD = (
    (re.compile(r"\b(yesterday|вчера)\b", re.I), "yesterday", 1, 1),
    (re.compile(r"\b(today|сегодня)\b", re.I), "today", 0, 0),
    (re.compile(r"\b(last\s+week|прошл(?:ой|ую|ая)\s+недел\w*)\b", re.I), "last_week", 7, 1),
    (re.compile(r"\b(this\s+week|на\s+этой\s+недел\w*)\b", re.I), "this_week", 6, 0),
)
_SOFT = re.compile(r"\b(recently|lately|недавно|в\s+последнее\s+время)\b", re.I)
_YMD = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _now(now=None):
    if isinstance(now, datetime):
        return now
    if now:
        for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(str(now)[:19], f)
            except Exception:
                pass
    return datetime.utcnow()


def resolve_time(query, now=None, since=None, until=None):
    """Explicit dates / yesterday / last week = hard filter. 'recently' = soft boost only."""
    q = query or ""
    now = _now(now)
    hard, phrase, since_s, until_s = False, None, since, until
    m = _YMD.search(q)
    if m:
        hard, phrase = True, m.group(1)
        since_s = since_s or (m.group(1) + " 00:00")
        until_s = until_s or (m.group(1) + " 23:59")
    else:
        for rx, name, back, until_back in _HARD:
            if rx.search(q):
                hard, phrase = True, name
                a = (now - timedelta(days=back)).strftime("%Y-%m-%d") + " 00:00"
                b = (now - timedelta(days=until_back)).strftime("%Y-%m-%d") + " 23:59"
                since_s, until_s = since_s or a, until_s or b
                break
    soft = bool(_SOFT.search(q)) and not hard
    if soft:
        phrase = "recently"
    return {"since": since_s, "until": until_s, "hard": hard, "soft": soft, "phrase": phrase,
            "now": now.strftime("%Y-%m-%d %H:%M:%S")}


def date_specific(query, window=None):
    w = window or resolve_time(query)
    return bool(w.get("hard") or _YMD.search(query or ""))


# ---------- retrieve ----------
def name_exact(uid, query, limit=40):
    from app import search_v2 as _v2
    names = _v2.anchors(query)
    if not names:
        return []
    try:
        conn = sqlite3.connect(_v2._db(uid), timeout=10)
    except Exception:
        return []
    try:
        _v2.sync(conn)
        clause = _ln.attach_vis(conn)
        seen, out = set(), []
        for n in names[:6]:
            st = _v2.stem(n)
            rows = conn.execute(
                "SELECT event_id, bm25(events_fts_stem) FROM events_fts_stem WHERE events_fts_stem MATCH ? "
                "AND event_id IN (SELECT event_id FROM event_metadata) %s "
                "ORDER BY bm25(events_fts_stem) LIMIT ?" % clause,
                ('"' + st.replace('"', "") + '"', limit)).fetchall()
            for eid, sc in rows:
                if eid not in seen:
                    seen.add(eid)
                    out.append((eid, float(-sc)))
                if len(out) >= limit:
                    return out
    except Exception as e:
        print("[search_pack] name_exact skipped: %s" % type(e).__name__, flush=True)
        return []
    finally:
        conn.close()
    return out[:limit]


def retrieve_wide(uid, query, top_k=50, since=None, until=None, exclude_imports=False, source=None):
    """Line-scoped wide retrieve. Returns the usual text_search dicts, extra keys allowed."""
    from app import q2s as _q2s
    k = max(50, int(top_k or 50))
    out = _q2s.text_core(uid, query, k, since, until, exclude_imports, source)
    have = {o.get("event_id") for o in out}
    extra = []
    try:
        extra = name_exact(uid, query, 40)
    except Exception as e:
        print("[search_pack] name branch skipped: %s" % type(e).__name__, flush=True)
    if extra:
        from app.search_text import _out as _fmt
        add = _fmt(uid, extra)
        out = out + [x for x in add if x.get("event_id") not in have]
    out = [o for o in out if _ln.visible(o.get("event_id"))]
    return derank_quotes(out[:k])


def _rowid_map(uid, eids):
    if not eids:
        return {}
    conn = sqlite3.connect(f"file:{db_path(uid)}?mode=ro", uri=True, timeout=10)
    try:
        out = {}
        for i in range(0, len(eids), 400):
            ch = [e for e in eids[i:i + 400] if e]
            if not ch:
                continue
            for rid, eid, ts, raw in conn.execute(
                    "SELECT rowid, event_id, time_str, raw_dialogue FROM event_metadata WHERE event_id IN (%s)"
                    % ",".join("?" * len(ch)), ch):
                out[eid] = {"rowid": rid, "time": ts, "raw": raw or ""}
    finally:
        conn.close()
    return out


def _hit_text(h):
    if not isinstance(h, dict):
        return ""
    if h.get("summary"):
        return str(h.get("summary") or "")
    if h.get("text"):
        return str(h.get("text") or "")
    if h.get("content"):
        return str(h.get("content") or "")
    centre = h.get("centre")
    if isinstance(centre, dict):
        return str(centre.get("text") or "")
    return ""


def _hit_time(h):
    if not isinstance(h, dict):
        return ""
    meta = h.get("metadata") if isinstance(h.get("metadata"), dict) else {}
    return str(meta.get("time_str") or h.get("date") or h.get("time") or "")


def _tokset(text):
    return set(re.findall(r"[a-zа-яё0-9]{4,}", (text or "").lower()))


def derank_quotes(hits, id_key="event_id"):
    """Move a newer quote or self-echo just below the older original. Keep both."""
    if not hits or len(hits) < 2:
        return list(hits or [])
    rows = []
    for i, h in enumerate(hits):
        if not isinstance(h, dict):
            rows.append(None)
            continue
        text = _hit_text(h)
        rows.append({
            "t": _hit_time(h),
            "toks": _tokset(text),
            "quote": bool(_QUOTE.search(text)) or bool(h.get("is_self")),
        })
    penalty = {}
    for i, a in enumerate(rows):
        if not a or not a["toks"]:
            continue
        for j, b in enumerate(rows):
            if not b or i == j or not b["toks"]:
                continue
            if not a["t"] or not b["t"] or a["t"] <= b["t"]:
                continue
            inter = len(a["toks"] & b["toks"])
            cover = inter / float(len(b["toks"]))
            own = inter / float(len(a["toks"]))
            if inter >= 4 and cover >= 0.45 and (a["quote"] or own >= 0.55):
                penalty[i] = j
                break
    order = list(range(len(hits)))
    for qi, oi in penalty.items():
        if order.index(qi) < order.index(oi):
            order.remove(qi)
            order.insert(order.index(oi) + 1, qi)
    out = []
    for i in order:
        h = hits[i]
        if not isinstance(h, dict):
            out.append(h)
            continue
        item = dict(h)
        if i in penalty:
            orig = hits[penalty[i]] if isinstance(hits[penalty[i]], dict) else {}
            try:
                base = float(orig.get("score") or 0)
            except (TypeError, ValueError):
                base = 0.0
            if base:
                item["score"] = round(base * 0.5, 5)
            item["echo_of"] = orig.get(id_key) or orig.get("ev") or orig.get("id")
        out.append(item)
    return out


def diversify(hits, query, window=None, gap=3):
    """Max 2 per episode (rowid gap), max 3 per calendar day unless the query is date-specific."""
    spec = date_specific(query, window)
    uid = ""
    if hits and "::" in str(hits[0].get("event_id") or ""):
        uid = hits[0]["event_id"].split("::", 1)[0]
    meta = _rowid_map(uid, [h.get("event_id") for h in hits]) if uid else {}
    per_ep, per_day, accepted, out = {}, {}, [], []
    for h in hits:
        eid = h.get("event_id")
        m = meta.get(eid) or {}
        rid = m.get("rowid") or 0
        day = str(m.get("time") or (h.get("metadata") or {}).get("time_str") or "")[:10]
        ep = rid
        for ar, ae in accepted:
            if abs(rid - ar) <= gap:
                ep = ae
                break
        if per_ep.get(ep, 0) >= 2:
            continue
        if (not spec) and day and per_day.get(day, 0) >= 3:
            continue
        per_ep[ep] = per_ep.get(ep, 0) + 1
        if day:
            per_day[day] = per_day.get(day, 0) + 1
        accepted.append((rid, ep))
        h = dict(h)
        h["_rowid"] = rid
        h["_day"] = day
        out.append(h)
        if len(out) >= 20:
            break
    try:
        out = lift_cited(uid, out, meta)
    except Exception as e:
        print("[search_pack] cite lift skipped: %s" % type(e).__name__, flush=True)
    if (os.environ.get("SKV_RECENCY_DEMOTE") or "0").strip().lower() in ("1", "on", "true", "yes"):
        try:
            out = demote_recent_restatements(out, meta)
        except Exception as e:
            print("[search_pack] recency demote skipped: %s" % type(e).__name__, flush=True)
    return derank_quotes(out)


def demote_recent_restatements(hits, meta, hours=72, jac=0.3):
    """GB-33 (Google advice b): a turn from the last `hours` that restates an older hit (stem Jaccard >= jac)
    and brings no new exact token (latin / digit) goes just below that older hit, so the older solution or
    architecture is not buried under retellings of the same problem."""
    from app.search_v2 import stem, tokens
    newest = max((str((meta.get(h.get("event_id")) or {}).get("time") or "") for h in hits), default="")
    if not newest:
        return hits
    try:
        cut = (datetime.strptime(newest[:16], "%Y-%m-%d %H:%M") - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return hits
    info = []
    for h in hits:
        m = meta.get(h.get("event_id")) or {}
        toks = [t for t in tokens((m.get("raw") or "")[:1500]) if len(t) >= 3]
        info.append({"t": str(m.get("time") or ""), "st": {stem(t) for t in toks},
                     "ex": {t.lower() for t in toks if re.search(r"[A-Za-z]", t) and re.search(r"\d", t) or "_" in t}})
    out = list(hits)
    for i, a in enumerate(info):
        if not a["t"] or a["t"] < cut or not a["st"]:
            continue
        for j, b in enumerate(info):
            if j == i or not b["t"] or b["t"] >= cut or not b["st"]:
                continue
            if len(a["st"] & b["st"]) / float(len(a["st"] | b["st"])) >= jac and not (a["ex"] - b["ex"]):
                hi, hj = out.index(hits[i]), out.index(hits[j])
                if hi < hj:
                    out.insert(hj, out.pop(hi))
                break
    return out


_CITE = re.compile(r"\b(remember_\d{8,}|grokexp_[0-9a-f]{8,}|profile_[0-9a-f]{10,}|task_skv_[0-9a-f]{8,})\b")


def lift_cited(uid, hits, meta, top=8, cap=2):
    """GB-31: a retelling that cites an older event ([ev:X]) puts X right above itself.

    The recap usually shares more words with the question than the original does, so it
    outranks it and the original falls out of the top 5. X is moved up when it is already in
    the list, or pulled in when it is not. At most `cap` originals, only from the first `top` hits.
    """
    if not uid or not hits:
        return hits
    out = list(hits)
    have = {str(h.get("event_id") or ""): i for i, h in enumerate(out)}
    moved = 0
    i = 0
    while i < min(top, len(out)) and moved < cap:
        h = out[i]
        eid = str(h.get("event_id") or "")
        m = meta.get(eid) or {}
        ts = str(m.get("time") or "")
        cited = []
        for cid in _CITE.findall(m.get("raw") or ""):
            full = uid + "::" + cid
            if full != eid and full not in cited:
                cited.append(full)
        for full in cited[:2]:
            j = have.get(full)
            if j is not None and j < i:
                continue
            if j is None:
                extra = _rowid_map(uid, [full]).get(full)
                if not extra or not _ln.visible(full):
                    continue
                if ts and extra.get("time") and str(extra["time"]) >= ts:
                    continue
                row = {"event_id": full, "score": h.get("score"), "source": "cited",
                       "metadata": {"time_str": extra.get("time")}, "summary": (extra.get("raw") or "")[:400],
                       "_rowid": extra.get("rowid") or 0, "_day": str(extra.get("time") or "")[:10], "cited_by": eid}
                meta[full] = extra
            else:
                if ts and str((meta.get(full) or {}).get("time") or "") >= ts:
                    continue
                row = dict(out.pop(j))
                row["cited_by"] = eid
            try:   # the turn re-sorts by score: the original sits just above its retelling there too
                cs = float(h.get("score") or 0)
                if cs and float(row.get("score") or 0) <= cs:
                    row["score"] = round(cs * 1.001, 6)
            except (TypeError, ValueError):
                pass
            out.insert(i, row)
            have = {str(x.get("event_id") or ""): k for k, x in enumerate(out)}
            moved += 1
            i += 1
            if moved >= cap:
                break
        i += 1
    return out[:20]


def _cover(conn, rowid):
    l1 = l2 = ""
    l1_id = l2_id = None
    try:
        r = conn.execute(
            "SELECT session_id, topic, summary_text FROM summary_l1 "
            "WHERE from_rowid <= ? AND to_rowid >= ? ORDER BY (to_rowid - from_rowid) ASC LIMIT 1",
            (rowid, rowid)).fetchone()
        if r:
            l1_id, l1 = r[0], ("%s: %s" % (r[1] or "", r[2] or "")).strip(": ")
    except Exception:
        pass
    try:
        r = conn.execute(
            "SELECT id, text FROM summary_l2_blocks WHERE from_rowid <= ? AND to_rowid >= ? "
            "AND source != 'legacy_summary_l2' ORDER BY (source='agent') DESC, (to_rowid - from_rowid) ASC LIMIT 1",
            (rowid, rowid)).fetchone()
        if r:
            l2_id, l2 = r[0], r[1] or ""
    except Exception:
        pass
    return l1, l2, l1_id, l2_id


def _neigh(conn, rowid, n):
    if n <= 0:
        return [], []
    b = conn.execute(
        "SELECT rowid, event_id, time_str, raw_dialogue FROM event_metadata WHERE rowid < ? ORDER BY rowid DESC LIMIT ?",
        (rowid, n)).fetchall() if rowid else []
    a = conn.execute(
        "SELECT rowid, event_id, time_str, raw_dialogue FROM event_metadata WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
        (rowid, n)).fetchall() if rowid else []
    return list(reversed(b)), a


def _ev(eid):
    return (eid or "").split("::")[-1]


def _part(eid, ts, raw, cap):
    t = raw or ""
    tok = est_tokens(t)
    cut = tok > cap
    if cut:
        t = _clip(t, cap)
    return {"ev": _ev(eid), "event_id": eid, "date": str(ts or "")[:16], "text": t,
            "truncated": cut, "tokens": min(tok, cap)}


def package(uid, hits, query, budget=None, window=None, centres=None):
    budget = budget_of(budget)
    n = n_hits(budget)
    if centres is None and not (window or {}).get("window_set"):
        n = max(n, CENTRES_DEFAULT)
    used, items, truncated = 0, [], False
    hint = "memory_search(focus_event_id=<ev>) for a wider episode; memory_recall_later for a deep search"
    if not hits:
        nxt = follow_next(query, [], 0, 0, True, "")
        return {"hits": [], "n": 0, "budget_tokens": budget, "window": window,
                "truncated": False, "hint": hint, "next": nxt}
    conn = sqlite3.connect(f"file:{db_path(uid)}?mode=ro", uri=True, timeout=10)
    try:
        for h in hits[:n]:
            eid = h.get("event_id")
            row = conn.execute(
                "SELECT rowid, event_id, time_str, raw_dialogue FROM event_metadata WHERE event_id=?",
                (eid,)).fetchone()
            if not row:
                # keep the summary-only hit
                summ = h.get("summary") or ""
                item = {"ev": _ev(eid), "event_id": eid, "date": (h.get("metadata") or {}).get("time_str"),
                        "score": h.get("score"), "centre": {"text": summ, "truncated": False},
                        "neighbours": [], "l1": "", "l2": "", "match_reason": h.get("source") or "search",
                        "truncated": False}
                items.append(item)
                used += est_tokens(summ) + 40
                continue
            rid, _, ts, raw = row
            try:
                from app import archive_recall as _ar
                if _ar.is_marker(raw):
                    t = _ar.full_text(conn, eid)
                    if t:
                        raw = t
            except Exception:
                pass
            centre = _part(eid, ts, raw, CAP_CENTRE)
            left = budget - used - 80
            rad = 1
            nb_tok = 0
            before, after = _neigh(conn, rid, 1)
            for _rid, _e, _t, _raw in before + after:
                nb_tok += min(est_tokens(_raw or ""), 180)
            if rad == 1 and nb_tok < 120 and left > 400:
                b2, a2 = _neigh(conn, rid, 2)
                before, after = b2, a2
                rad = 2
            neigh = [_part(e, t, r, 180) for _, e, t, r in before + after]
            l1, l2, l1_id, l2_id = _cover(conn, rid)
            l1s, l2s = _clip(l1, 120) if l1 else "", _clip(l2, 60) if l2 else ""
            reason = h.get("source") or "hybrid"
            if h.get("score") is not None:
                reason = "%s score=%.4f" % (reason, float(h["score"]))
            item = {"ev": _ev(eid), "event_id": eid, "date": str(ts or "")[:16], "score": h.get("score"),
                    "centre": centre, "neighbours": neigh, "neighbour_radius": rad,
                    "l1": l1s, "l2": l2s, "l1_id": ("l1:%s" % l1_id) if l1_id else None,
                    "l2_id": ("l2:%s" % l2_id) if l2_id else None,
                    "match_reason": reason,
                    "truncated": bool(centre.get("truncated") or any(x.get("truncated") for x in neigh))}
            cost = centre.get("tokens", 0) + sum(x.get("tokens", 0) for x in neigh) + est_tokens(l1s) + est_tokens(l2s) + 50
            floor = min(CENTRES_DEFAULT, len(hits)) if not (window or {}).get("window_set") else 1
            if items and used + cost > budget and len(items) >= floor:
                truncated = True
                break
            if items and used + cost > budget and len(items) < floor:
                neigh = []
                item["neighbours"] = []
                item["neighbour_radius"] = 0
                cost = centre.get("tokens", 0) + est_tokens(l1s) + est_tokens(l2s) + 50
            used += cost
            items.append(item)
            if len(items) >= n:
                if len(hits) > n:
                    truncated = True
                break
    finally:
        conn.close()
    if truncated:
        hint = "truncated:true — open one hit with memory_search(focus_event_id=<ev>); deeper: memory_recall_later"
    return {"hits": items, "n": len(items), "budget_tokens": budget, "tokens_used": used,
            "window": window, "truncated": truncated, "hint": hint}


def expand(uid, focus_event_id, radius=4, budget=None):
    """Wider episode around one event (old memory_lens / memory_event)."""
    budget = budget_of(budget)
    eid = focus_event_id if "::" in (focus_event_id or "") else "%s::%s" % (uid, focus_event_id)
    conn = sqlite3.connect(f"file:{db_path(uid)}?mode=ro", uri=True, timeout=10)
    try:
        row = conn.execute(
            "SELECT rowid, event_id, time_str, raw_dialogue FROM event_metadata WHERE event_id=? OR event_id LIKE ?",
            (eid, "%::" + (focus_event_id or "").split("::")[-1])).fetchone()
        if not row:
            nxt = "nothing found: memory_recall_later(query=%s)" % json.dumps(focus_event_id or "", ensure_ascii=False)
            return {"hits": [], "n": 0, "focus_event_id": focus_event_id, "truncated": False,
                    "hint": "unknown event_id", "next": nxt}
        rid, eid, ts, raw = row
        archived = False
        try:
            from app import archive_recall as _ar
            if _ar.is_marker(raw):
                t = _ar.full_text(conn, eid)
                if t:
                    raw, archived = t, True
        except Exception:
            pass
        rad = max(1, min(int(radius or 4), 8))
        before, after = _neigh(conn, rid, rad)
        centre = _part(eid, ts, raw, 800)
        neigh = [_part(e, t, r, 300) for _, e, t, r in before + after]
        l1, l2, l1_id, l2_id = _cover(conn, rid)
        item = {"ev": _ev(eid), "event_id": eid, "date": str(ts or "")[:16], "score": None,
                "centre": centre, "neighbours": neigh, "neighbour_radius": rad,
                "l1": _clip(l1, 200) if l1 else "", "l2": _clip(l2, 120) if l2 else "",
                "l1_id": ("l1:%s" % l1_id) if l1_id else None,
                "l2_id": ("l2:%s" % l2_id) if l2_id else None,
                "match_reason": "focus", "truncated": bool(centre.get("truncated")),
                "archived": archived}
    finally:
        conn.close()
    nxt = follow_next("", [item], 0, 1, True, eid)
    return {"hits": [item], "n": 1, "focus_event_id": eid, "budget_tokens": budget,
            "truncated": item["truncated"], "archived": archived,
            "hint": "memory_search(query, since, until) for a time window; memory_recall_later for a deep search",
            "next": nxt}


def search(uid, query="", top_k=None, since=None, until=None, exclude_imports=False, source=None,
           focus_event_id="", budget=None, now=None, radius=4, offset=0, date=None, time=None, limit=None):
    """One call = one answer package. Used by memory_search, turn facts, /memory follow-up.

    A date / since / until window is filtered first and ranked inside the window (B11).
    Phrases in the query ("yesterday", "last week") are not a window: the agent passes dates.
    """
    from app.search_window import WindowError, parse as parse_window, relative_phrase, run as window_run, EXAMPLE
    if focus_event_id:
        raise WindowError(
            400, "focus_removed",
            "focus_event_id is not a search parameter. Find that event, read its date, then search a window around it.",
            'memory_search(query="...", since="2023-03-01", until="2023-03-07")')
    bounds = parse_window(date, since, until, time, now=now)
    if bounds["window_set"]:
        return window_run(uid, query, date=date, since=since, until=until, time=time, budget=budget,
                          limit=limit, offset=offset, exclude_imports=exclude_imports, now=now)
    if not (query or "").strip():
        raise WindowError(400, "query_required",
                          "No window and no query. Pass a query, or set date / since / until. "
                          "If you do not know when, pass time=unknown with the query.",
                          EXAMPLE)
    offset = max(0, int(offset or 0))
    use_since = None
    use_until = None
    window = {"since": None, "until": None, "hard": False, "soft": False, "phrase": None,
              "window_set": False, "now": None}
    b = budget_of(budget)
    n = n_hits(b) if top_k is None else max(1, min(10, int(top_k)))
    wide = retrieve_wide(uid, query, top_k=50, since=use_since, until=use_until,
                         exclude_imports=exclude_imports, source=source)
    gap = int(_mcfg().get("lens_gap", 3) or 3)
    div = diversify(wide, query, window, gap=gap)
    sliced = div[offset:offset + n]
    pack = package(uid, sliced, query, budget=b, window=window)
    pack["window"] = window
    pack["retrieved"] = len(wide)
    pack["offset"] = offset
    pack["total"] = len(div)
    for i, h in enumerate(pack.get("hits") or []):
        h["rank"] = offset + i + 1
    pack["next"] = follow_next(query, pack.get("hits") or [], offset, len(div), True, "")
    pack["window_set"] = False
    pack["note"] = "no window set"
    pack["covered_window"] = "all time (window unknown)"
    pack["total_in_window"] = None
    pack["offset"] = offset
    pack["next_offset"] = (offset + len(pack.get("hits") or [])) if (offset + len(pack.get("hits") or []) < len(div)) else None
    pack["has_more"] = pack["next_offset"] is not None
    if relative_phrase(query):
        pack["hint"] = ("No window set. Convert the date yourself and pass date or since/until. Example: %s. %s"
                        % (EXAMPLE, pack.get("hint") or "")).strip()
    return pack
