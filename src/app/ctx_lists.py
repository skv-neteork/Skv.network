"""List A and list B for the numbered context block.

No embedding call lives in this module. The default search runs only when
this account already has a vector index, and it never syncs FTS. A missing
index returns empty lists, and the block keeps the turn's own facts.

List A is the top 8 of the raw message, with no cosine floor.
List B is the top 8 of search_as plus associations, cosine at or above
b_cos (default 0.45), plus one neighbour step: a second search on that
text joined with the short text of the first hits. An empty search_as,
or "-", leaves list B empty. A list is joined; blank pieces and "-" drop.
The search account is the memory line of the key, not the constitution caller.
"""
import os
import re
import sqlite3

from app import ctx_label

_SEARCH = None
_LAST_VEC = None   # query vector of the last list-A search; reused for the L1 index (C16 item 16)
_MEMORY_USER = None
_SEEN_USER = ""
_STORE = "/data/skv/metadata_store"
_MASTER = "/data/skv/metadata_store/shared_master.db"


def set_search(fn):
    """Install search_fn(text) -> rows. None restores the default."""
    global _SEARCH
    _SEARCH = fn


def set_memory_user(fn):
    """Install memory_user(token) -> user_id. None restores the read-only lookup."""
    global _MEMORY_USER
    _MEMORY_USER = fn


def seen_user():
    """Account id the last for_turn searched. Empty before the first call."""
    return _SEEN_USER


def _account(user):
    return "".join(c for c in (user or "") if c.isalnum() or c in ("_", "-"))


def _text(value):
    """One search string. A list is joined. Blank pieces and '-' drop."""
    if isinstance(value, (list, tuple)):
        return " ".join(p for p in (_text(item) for item in value) if p).strip()
    if value is None:
        return ""
    s = str(value).strip()
    if not s or s == "-":
        return ""
    return s


def _piece(text):
    return _text(text)


def _user_from_key(token):
    """user_id for an active key. Read-only. Empty when the key is unknown."""
    token = str(token or "").strip()
    if not token:
        return ""
    from app.api_keys import MASTER_DB, hash_key, internal_user
    iu = internal_user(token)
    if iu:
        return str(iu)
    conn = sqlite3.connect("file:%s?mode=ro" % MASTER_DB, uri=True, timeout=3)
    try:
        row = conn.execute(
            "SELECT user_id FROM user_api_keys WHERE api_key IN (?, ?) AND is_active=1 "
            "AND (expires_at IS NULL OR expires_at > datetime('now')) LIMIT 1",
            (token, hash_key(token)),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return ""
    return str(row[0])


def memory_user(token, fallback=""):
    """Memory-line user for this key. Never raises. Does not write."""
    user = ""
    try:
        if _MEMORY_USER is not None:
            user = str(_MEMORY_USER(token) or "").strip()
        else:
            user = _user_from_key(token)
    except Exception:
        user = ""
    if not user:
        user = str(fallback or "").strip()
    return user


def _rows(raw):
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            eid = str(item.get("event_id") or item.get("ev") or "").strip()
            if eid.startswith("ev:"):
                eid = eid[3:]
            if not eid:
                continue
            cos = item.get("cos")
            if cos is None:
                cos = item.get("score")
            text = item.get("text") or item.get("fact") or item.get("summary") or ""
            out.append({"event_id": eid, "text": str(text), "cos": cos})
        elif isinstance(item, (list, tuple)) and item:
            eid = str(item[0] or "").strip()
            if not eid:
                continue
            cos = item[1] if len(item) > 1 else None
            text = item[2] if len(item) > 2 else ""
            out.append({"event_id": eid, "text": str(text or ""), "cos": cos})
    return out


def _keep_line(rows, allow):
    if allow is None:
        return rows
    ok = {str(x) for x in allow if x}
    if not ok:
        return []
    tails = {x.split("::")[-1] for x in ok}
    out = []
    for row in rows:
        eid = row["event_id"]
        if eid in ok or eid.split("::")[-1] in tails:
            out.append(row)
    return out


def _top_unique(rows, n, floor=None):
    out = []
    seen = set()
    for row in rows:
        eid = row["event_id"]
        if eid in seen:
            continue
        if floor is not None:
            try:
                if float(row.get("cos")) < floor:
                    continue
            except (TypeError, ValueError):
                continue
        seen.add(eid)
        out.append(row)
        if len(out) >= n:
            break
    return out


def _index_ready(user):
    """True only when this account's vector file is already on disk. No model load."""
    name = _account(user)
    if not name:
        return False
    tag = (os.environ.get("SKV_EMBED") or "").strip()
    if tag == "bge":
        directory = "/data/skv/hnsw"
    elif tag and tag != "mml12":
        directory = "/data/skv/hnsw_%s" % tag
    else:
        directory = "/data/skv/hnsw_mml12"
    return os.path.isfile(os.path.join(directory, name + ".hnsw"))


def _event_texts(user, ids):
    """Short event text, read-only. Missing shelf returns {}. Never creates a db."""
    name = _account(user)
    if not name or not ids:
        return {}
    path = os.path.join(_STORE, name + ".db")
    if not os.path.isfile(path):
        return {}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3)
        try:
            marks = ",".join("?" * len(ids))
            rows = conn.execute(
                "SELECT event_id, substr(coalesce(raw_dialogue,''), 1, 500) "
                "FROM event_metadata WHERE event_id IN (%s)" % marks,
                list(ids),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return {}
    return {eid: (txt or "") for eid, txt in rows if eid}


def _vector_hits(user, text):
    from app import semantic as sem
    from app.search_line import take
    global _LAST_VEC
    hits, _vec = sem.semantic_events(user, text, k=40)
    _LAST_VEC = _vec
    hits = take(list(hits or []), 24)
    texts = _event_texts(user, [e for e, _s in hits])
    return [{"event_id": e, "cos": c, "text": texts.get(e, "")} for e, c in hits]


def _default_search(user):
    def search(text):
        try:
            if not (text or "").strip() or not _index_ready(user):
                return []
            return _vector_hits(user, text)
        except Exception:
            return []
    return search


def line_allow(user, chain_id):
    """Event ids on this chain. None when the shelf cannot be read. Read-only."""
    if not user or not chain_id or not os.path.isfile(_MASTER):
        return None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % _MASTER, uri=True, timeout=3)
        try:
            rows = conn.execute(
                "SELECT event_id FROM event_lines WHERE user_id=? AND chain_id=?",
                (user, chain_id),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return None
    return [r[0] for r in rows if r and r[0]]


def for_turn(user, message, search_as="", associations="", search_fn=None, allow_ids=None):
    """Return (list_a, list_b). Never raises. Does not write."""
    global _SEEN_USER, _LAST_VEC
    _SEEN_USER = user or ""
    _LAST_VEC = None
    try:
        return _build(user, message, search_as, associations, search_fn, allow_ids)
    except Exception:
        return [], []


def _build(user, message, search_as, associations, search_fn, allow_ids):
    from app.ctx_v2 import b_cos, fetch_lists, strip_meta
    fn = search_fn if search_fn is not None else _SEARCH
    if fn is None:
        fn = _default_search(user)
    raw_message = strip_meta(message or "").strip()

    # Status/recent shortcut.  If the turn is a short status-style line and the
    # flag is on, recent dialogue rows are the whole context block.  The helper
    # never raises; a failure simply falls through to the normal path.
    try:
        status_recent_flag = (os.environ.get("SKV_CTX_STATUS_RECENT", "1") or "1").strip().lower()
        status_recent_on = status_recent_flag in ("1", "on", "true", "yes")
        if status_recent_on and ctx_label.is_status(message, search_as):
            path = os.path.join(_STORE, _account(user) + ".db")
            recent = ctx_label.recent_rows(path, 5)
            if recent:
                return recent, []
    except Exception:
        pass

    b_text = " ".join(p for p in (_piece(search_as), _piece(associations)) if p).strip()

    def run_a():
        if not raw_message:
            return []
        return fn(raw_message)

    def run_b():
        if not b_text:
            return []
        return fn(b_text)

    a_raw, b_raw = fetch_lists(run_a, run_b)
    list_a = _top_unique(_keep_line(_rows(a_raw), allow_ids), 8, floor=None)
    if not b_text:
        return list_a, []
    floor = b_cos()
    kept = _top_unique(_keep_line(_rows(b_raw), allow_ids), 8, floor=floor)
    bits = []
    for row in kept[:3]:
        bit = (row.get("text") or "").strip()
        if bit:
            bits.append(bit[:80])
    if bits:
        extra = (b_text + " " + " ".join(bits)).strip()
        if extra != b_text:
            more = _top_unique(_keep_line(_rows(fn(extra)), allow_ids), 8, floor=floor)
            have = {row["event_id"] for row in kept}
            for row in more:
                if row["event_id"] in have:
                    continue
                kept.append(row)
                have.add(row["event_id"])
                if len(kept) >= 8:
                    break
    return list_a, kept


def attach(reply, user, message="", search_as="", associations="", session_id="",
           used_ids="", reminder_status="", facts=None, allow_ids=None,
           compact=False, is_rest=False, turn_mode=None, topics=None):
    """Set reply['ctx'] (or reply['memory'] when SKV_MEMORY_V2=1) from the two lists."""
    from app.ctx_v2 import (
        enabled, maybe_attach, parse_expand_ids, parse_short_ids,
        load_map, save_map, mark_used, expand_items, record_expand, b_cos,
    )
    from app import memory_merge as _mm
    msg = message or ""
    sa = _text(search_as)
    assoc = _text(associations)
    mem_v2 = _mm.enabled()

    if not enabled() and not mem_v2:
        return reply
    if not isinstance(reply, dict):
        return reply

    already_merged = bool(reply.get("_mem_v2_done"))
    if already_merged and not facts:
        return reply

    chat = turn_mode == "chat"   # revised 13.12: chat keeps the memory search (reduced, personal-first)
    list_a, list_b = for_turn(
        user, msg, search_as=sa, associations=assoc,
        allow_ids=allow_ids,
    )

    # Label candidates and optionally append a couple of L1 candidates to list B.
    path = os.path.join(_STORE, _account(user) + ".db")
    try:
        if list_a or list_b:
            list_a = ctx_label.label_rows(path, list_a)
            list_b = ctx_label.label_rows(path, list_b)
            query = " ".join(p for p in (msg, sa, assoc) if p).strip()
            extra = ctx_label.l1_candidates(path, query, k=2) + ctx_label.l2_candidates(path, query, k=1)
            try:   # L1 index: vector hits on the same query vector (flag SKV_CTX_L1_VEC, default on)
                if (os.environ.get("SKV_CTX_L1_VEC", "1") or "1").strip().lower() in ("1", "on", "true", "yes") and _LAST_VEC is not None and _index_ready(user):
                    from app import semantic
                    for eid, score in semantic.search_l1(user, _LAST_VEC, k=2) or []:
                        if str(eid).startswith("l1:") and float(score) >= 0.45:
                            r1 = ctx_label.l1_row_by_id(path, eid, float(score))
                            if r1:
                                extra.append(r1)
            except Exception:
                pass
            if extra:
                existing = {row["event_id"] for row in list_b if isinstance(row, dict) and row.get("event_id")}
                for row in extra:
                    eid = row.get("event_id")
                    if eid and eid not in existing:
                        list_b.append(row)
                        existing.add(eid)
    except Exception:
        pass

    want = []
    if chat:   # annotate rows so chat ranking can tell work-stamped events from personal/unstamped ones
        try:
            from app import topics as _tp
            for _rows_ in (list_a, list_b, facts):
                _tp.annotate(path, user, _rows_ or [])
            if not mem_v2:
                list_a = _tp.chat_rank(list_a)[:_tp.CHAT_MAX_HITS]
                list_b = _tp.chat_rank(list_b)[:_tp.CHAT_MAX_HITS]
                if facts:
                    facts = _tp.chat_rank(facts)[:_tp.CHAT_MAX_HITS]
                _tp.strip_annotations(list_a, list_b, facts)
        except Exception:
            pass
    if turn_mode and not chat:   # T93-TOPICS: same-topic hits first, other-topic noise dropped when enough match
        try:
            from app import topics as _tp
            want = [t for t in (topics or []) if t and t != "general"]
            if want:
                _orig = (list_a, list_b, facts)
                for _rows_ in _orig:
                    _tp.annotate(path, user, _rows_ or [])
                if not mem_v2:
                    list_a = _tp.filter_by_topic(list_a, want)
                    list_b = _tp.filter_by_topic(list_b, want)
                    facts = _tp.filter_by_topic(facts or [], want)
                    _tp.strip_annotations(*_orig, list_a, list_b, facts)
        except Exception:
            want = []

    links_topic = "general"
    links_on = False
    try:   # T93-LINKS: learn from used_ids marks (old map is still in place), then v1 lists get the same filter
        if turn_mode:
            links_topic = next((t for t in (topics or []) if t), "general")
        if not already_merged:
            from app import memory_links as _ml
            if used_ids:
                _marks = _ml.parse_marks(used_ids)
                if any(_marks[k] for k in ("plus", "minus", "same", "newer", "wrong", "found")):
                    _ml.apply_marks(user, session_id or "", links_topic, _marks, query_text=msg, search_as=sa, path=path)
            links_on = _ml.enabled()
            if links_on and not mem_v2:
                list_a = _ml.adjust_rows(user, list_a, links_topic, path=path)
                list_b = _ml.adjust_rows(user, list_b, links_topic, path=path)
                if facts:
                    facts = _ml.adjust_rows(user, facts, links_topic, path=path)
                links_on = False
    except Exception:
        links_on = False

    if mem_v2:
        prev_expand = (reply.get("memory") or {}).get("expand") if already_merged and isinstance(reply.get("memory"), dict) else None
        mem, short_map, alias_facts = _mm.build_memory(
            facts=facts or [],
            list_a=list_a,
            list_b=list_b,
            query=msg,
            search_as=sa,
            b_floor=b_cos(),
            topics=want, turn_mode=turn_mode or "work",
            links_user=user if links_on else "", links_path=path, links_topic=links_topic,
        )
        if want or chat:
            try:
                from app import topics as _tp
                _tp.strip_annotations(list_a, list_b, facts)
            except Exception:
                pass
        if not already_merged:
            old_map = load_map(session_id or "", None) or {}
            expand_sids = parse_expand_ids(used_ids)
            used_sids = parse_short_ids(used_ids)
            mark_event_ids = [
                old_map[sid] for sid in used_sids
                if sid not in expand_sids and sid in old_map
            ]
            if mark_event_ids:
                mark_used(session_id or "", mark_event_ids)
            if expand_sids:
                expanded = expand_items(session_id or "", expand_sids, path, None)
                if expanded:
                    mem["expand"] = expanded
                    record_expand(session_id or "", expanded)
        elif prev_expand:
            mem["expand"] = prev_expand
        save_map(session_id or "", short_map, None)   # chat keeps the map so used_ids still resolve
        try:
            from app.used_ev import note_turn_usage
            note_turn_usage(session_id or "", str(reply.get("event_id") or session_id or ""), used_ids, short_map)
        except Exception:
            pass
        try:
            from app.turn_layer import polish_json as _pj
            mem_wrap = {"memory": mem}
            _pj(mem_wrap)
            mem = mem_wrap.get("memory") or mem
        except Exception:
            pass
        reply["memory"] = mem
        reply["_mem_v2_done"] = True
        reply.pop("ctx", None)
        reply.pop("facts_note", None)
        reply.pop("facts_seen", None)
        if is_rest and not compact:
            reply["facts"] = alias_facts
        else:
            reply.pop("facts", None)
        return reply

    kw = dict(
        message=msg, search_as=sa, associations=assoc,
        session_id=session_id or "", used_ids=used_ids or "", reminder_status=reminder_status or "",
        facts=facts or [],
        db_path=path,
    )
    if list_a or list_b:
        kw["list_a"] = list_a
        kw["list_b"] = list_b
    out = maybe_attach(reply, **kw)
    if chat and isinstance(out, dict) and isinstance(out.get("ctx"), dict):
        _cap_chat_ctx(out["ctx"])
    _note_access(user, out)
    return out


def _cap_chat_ctx(block):
    """Chat mode, v1 numbered block: keep the first CHAT_MAX_HITS lines and drop map entries of the removed ones."""
    try:
        from app import topics as _tp
        cap = _tp.CHAT_MAX_HITS
        lines = block.get("lines")
        if not isinstance(lines, list) or len(lines) <= cap:
            return
        keep_ids = set()
        for ln in lines[:cap]:
            m = re.match(r"\s*(m\d+)\b", str(ln))
            if m:
                keep_ids.add(m.group(1))
        block["lines"] = lines[:cap]
        mp = block.get("map")
        if isinstance(mp, dict) and keep_ids:
            block["map"] = {k: v for k, v in mp.items() if k in keep_ids}
        if isinstance(block.get("n"), int):
            block["n"] = len(block["lines"])
    except Exception:
        pass


def _note_access(user, reply):
    """Used or expanded ctx events count as accessed: the cold archive keeps them hot (C16 item 11)."""
    try:
        ctx = reply.get("ctx") if isinstance(reply, dict) else None
        if not isinstance(ctx, dict):
            return 0
        ids = []
        for x in list(ctx.get("used_resolved") or []) + list(ctx.get("expand") or []):
            eid = x.get("event_id") if isinstance(x, dict) else x
            if isinstance(eid, str) and eid:
                ids.append(eid)
        if not ids:
            return 0
        path = os.path.join(_STORE, _account(user) + ".db")
        if not os.path.isfile(path):
            return 0
        from app import archive_store
        return archive_store.note_access(path, ids)
    except Exception:
        return 0
