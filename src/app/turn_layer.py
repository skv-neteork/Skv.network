"""T93 block 2: turn-layer schedule, cube mix, birthdays, token caps."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date

STEP_ONE_GAP_SEC = max(60, int(os.environ.get("SKV_STEP_ONE_GAP_SEC", "3600") or "3600"))
IDLE_DELTA_GAP_SEC = max(60, int(os.environ.get("SKV_IDLE_DELTA_GAP_SEC", "43200") or "43200"))

LAYER_EVERY = 10
CADENCE_PROFILE_TURN = 8
CADENCE_BOARD_TURN = 9
CADENCE_PROJECT_TURN = 10
FACT_N = 10
CUBE_PROVEN = 3
CUBE_FRESH = 2
CUBE_MAX = 5
TOKEN_NORMAL = 1500
TOKEN_STEP_ONE = 5000

PROTECTED = (
    "seal", "duty", "duties", "duty_now", "gate_info", "context_gate",
    "duty_result",
    "error", "ok", "status", "verdict", "mode", "turn_mode",
    "used_ids", "used_fact_ids", "event_id", "next_step", "guidance",
    "ctx", "memory", "profile_errors", "board_error", "board_note_warning", "reason",
    "board_version", "active_project", "project_folder", "project_profile", "project_map", "project_map_text", "project_map_skeleton", "project_view", "map_updated", "pinned", "agents_alert",
    "board_changed_by", "board_changed_ids", "board_changed_summary",
    "project_changed_by", "project_changed_ids", "project_changed_summary",
    "profile_changed_by", "profile_changed_ids", "profile_changed_summary",
    "layer_tokens", "layer_mode", "step_one", "step_one_context", "idle_delta", "housekeeping_ack", "reminders", "focus", "deep_search", "deep_search_call",
    "saved", "updated", "answer_check", "review_needed", "review_reason", "unsealed_gaps", "unsealed_gaps_total", "server_time",
)

_BDAY = re.compile(r"рожден|birthday|годовщин|anniversar|юбиле", re.I)

# Prefer these when trimming a payload that is over budget.
_TRIM_KEYS = (
    "desk", "desk_delta", "while_away", "portfolio", "first_connect_harvest",
    "profile_digest", "search_language_rule", "constitution_full",
    "constitution_manifest", "self_check", "window_hint",
)


def _recap_empty(recap):
    if recap is None:
        return False
    if recap in ("", [], {}, ()):
        return True
    if isinstance(recap, str) and recap.strip() in ("", "[]", "{}", "null"):
        return True
    return False


def auto_step_one(st, recap=None, first=False, existed=False, now=None, gap_sec=None):
    """Soft step_one: idle >= gap, or one empty-recap on legacy state without last_at. Updates last_at."""
    st = st if isinstance(st, dict) else {}
    now_ts = time.time() if now is None else float(now)
    gap = STEP_ONE_GAP_SEC if gap_sec is None else int(gap_sec)
    fire = bool(first)
    last = float(st.get("last_at") or 0)
    if last and (now_ts - last) >= gap:
        fire = True
    if recap is not None and not _recap_empty(recap):
        st["empty_recap_step"] = 0
    if existed and (not first) and (not last) and _recap_empty(recap) and not st.get("empty_recap_step"):
        fire = True
        st["empty_recap_step"] = 1
    st["last_at"] = now_ts
    return fire


def idle_delta_due(st, first=False, existed=False, now=None, gap_sec=None):
    """Return (due, prev_last_at) when >=12h elapsed in the same session, and update st['last_at']."""
    st = st if isinstance(st, dict) else {}
    now_ts = time.time() if now is None else float(now)
    gap = IDLE_DELTA_GAP_SEC if gap_sec is None else int(gap_sec)
    prev_last = float(st.get("last_at") or 0)
    due = bool((not first) and existed and prev_last > 0 and (now_ts - prev_last) >= gap)
    st["last_at"] = now_ts
    return due, prev_last


def _norm_ts_str(ts):
    s = str(ts or "").strip().replace("T", " ").replace("Z", "")
    if "." in s:
        s = s.split(".", 1)[0]
    if len(s) > 10 and "+" in s[10:]:
        s = s[:10] + s[10:].split("+", 1)[0]
    s = s.strip()
    if len(s) == 10:
        return s + " 00:00:00"
    if len(s) == 16:
        return s + ":00"
    return s[:19]


def _clip_word_boundary(text, max_chars):
    """Clip text to <= max_chars without cutting mid-word."""
    s = str(text or "")
    if max_chars <= 0:
        return ""
    if len(s) <= max_chars:
        return s
    head = s[:max_chars]
    # If we are in the middle of a word, back up to the last whitespace.
    if not s[max_chars].isspace() and head and not head[-1].isspace():
        sp = head.rfind(" ")
        if sp > 0:
            head = head[:sp].rstrip(" ,;:-")
    else:
        head = head.rstrip()
    return head


def build_idle_delta(user, since_ts, actor_id="", chain_id="", events_db="", now=None, limit=8):
    """Compact delta after >=12h idle in the same session: other agents' events + board changes.

    Returns None if nothing changed since `since_ts` (so caller omits the field completely).
    """
    from datetime import datetime, timezone
    if not user or not since_ts:
        return None
    since_str = datetime.fromtimestamp(float(since_ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    actor_low = str(actor_id or "").strip().lower()
    ch = str(chain_id or "").strip()

    events = []
    try:
        import sqlite3
        from app import step_one_pack as _s1p
        conn = _s1p._open_events_conn(user, events_db=events_db)
        if conn is not None:
            try:
                cols = _s1p._table_cols(conn, "event_metadata")
                if cols:
                    ts_col = "time_str" if "time_str" in cols else ("created_at" if "created_at" in cols else "")
                    actor_col = next((c for c in ("actor_agent_id", "actor_id", "author_id") if c in cols), "")
                    ess_col = "essence" if "essence" in cols else ("raw_dialogue" if "raw_dialogue" in cols else "''")
                    if ts_col and actor_col:
                        ch_sql, ch_params = _s1p._chain_filter_sql(cols, ch, user=user)
                        sql = (
                            f"SELECT event_id, {ts_col}, {actor_col}, {ess_col} "
                            f"FROM event_metadata WHERE {actor_col} IS NOT NULL AND {actor_col} != '' "
                            f"{ch_sql} ORDER BY rowid DESC LIMIT 80"
                        )
                        rows = conn.execute(sql, ch_params).fetchall()
                        for eid, ts_val, row_actor, ess in rows:
                            norm_t = _norm_ts_str(ts_val)
                            if not norm_t or norm_t <= since_str:
                                continue
                            ra = str(row_actor or "").strip()
                            if not ra:
                                continue
                            if actor_low and ra.lower() == actor_low:
                                continue
                            events.append({
                                "ev": _s1p._short_eid(eid),
                                "actor": ra,
                                "time": norm_t,
                                "summary": _clip_word_boundary(re.sub(r"\s+", " ", str(ess or "")).strip(), 140),
                            })
                            if len(events) >= limit:
                                break
                        events.reverse()
            finally:
                conn.close()
    except Exception:
        events = []

    board_changes = []
    try:
        from app import board as _bd
        if _bd.shelf_exists(user):
            ch_opt = None if ch in ("", "session") else ch
            all_items = _bd.items(user, True, chain_id=ch_opt, now=now)
            for it in all_items:
                if not isinstance(it, dict):
                    continue
                ut = _norm_ts_str(it.get("updated_at") or "")
                if not ut or ut <= since_str:
                    continue
                board_changes.append({
                    "id": str(it.get("item_id") or ""),
                    "kind": str(it.get("kind") or ""),
                    "status": str(it.get("status") or ""),
                    "project": str(it.get("project") or "inbox"),
                    "title": _clip_word_boundary(str(it.get("title") or it.get("body") or "").strip(), 100),
                    "updated_at": ut,
                })
            board_changes.sort(key=lambda x: x.get("updated_at") or "")
            board_changes = board_changes[-limit:]
    except Exception:
        board_changes = []

    if not events and not board_changes:
        return None
    out = {"since": since_str}
    if events:
        out["events"] = events
    if board_changes:
        out["board_changes"] = board_changes
    return out


def layers_due(turn_n, last_shown, step_one=False):
    """True when profile/board/project should be attached.

    Cadence is counted from the turn they were last shown, not turn % 10.
    step_one (first turn, compressed, or explicit) always includes them.
    """
    if step_one:
        return True
    try:
        n = int(turn_n or 0)
    except (TypeError, ValueError):
        n = 0
    if last_shown in (None, "", False):
        return True
    try:
        shown = int(last_shown)
    except (TypeError, ValueError):
        return True
    return (n - shown) >= LAYER_EVERY


def cadence_slot(turn_n, base_turn=0, step_one=False):
    """Staggered 10-turn periodic cadence:
      - step_one: all layers (profile + board + project)
      - cycle turn 8: full profile
      - cycle turn 9: full board (all open notes, tasks, resources)
      - cycle turn 10: full active project + project_map_skeleton + project rules
      - cycle turns 1..7: lean normal turn
    """
    if step_one:
        return {"profile": True, "board": True, "project": True, "cycle_turn": 0}
    try:
        n = int(turn_n or 0)
    except (TypeError, ValueError):
        n = 0
    try:
        base = int(base_turn or 0)
    except (TypeError, ValueError):
        base = 0
    offset = n - base
    if offset <= 0:
        cycle_turn = 1
    else:
        cycle_turn = ((offset - 1) % LAYER_EVERY) + 1
    return {
        "profile": cycle_turn == CADENCE_PROFILE_TURN,
        "board": cycle_turn == CADENCE_BOARD_TURN,
        "project": cycle_turn == CADENCE_PROJECT_TURN,
        "cycle_turn": cycle_turn,
    }


def layer_due_for(layer, turn_n, base_turn=0, step_one=False):
    """Return True if a specific layer ('profile'|'board'|'project') is due on this turn."""
    slot = cadence_slot(turn_n, base_turn=base_turn, step_one=step_one)
    return bool(slot.get(str(layer or "").strip().lower(), False))


def is_heavy_cadence_slot(slot, step_one=False):
    """True on periodic heavy-layer turns 8 (profile), 9 (board), 10 (project)."""
    if step_one or not isinstance(slot, dict):
        return False
    return bool(slot.get("profile") or slot.get("board") or slot.get("project"))


def summary_window_open(turn_n, base_turn=0, step_one=False):
    """True when L1/L2 summary_due / l1_overdue may be attached (cycle turns 1..7, not 8..10)."""
    slot = cadence_slot(turn_n, base_turn=base_turn, step_one=step_one)
    return not is_heavy_cadence_slot(slot, step_one=step_one)


def _is_summary_duty(item):
    """True if a duty entry is an L1/L2 summary_due or l1_overdue prompt."""
    if isinstance(item, dict):
        did = str(item.get("id") or "").strip().lower()
        kind = str(item.get("kind") or "").strip().lower()
        if did in ("l1_overdue", "l2_overdue", "summary_due") or kind == "summary":
            return True
        if not did and any(k in item for k in ("l1", "l2", "l1_package", "l2_package", "l1_pending", "l2_pending")):
            return True
        return False
    if isinstance(item, str):
        s = item.strip().lower()
        if not s:
            return False
        if s.startswith(("{'l1'", '{"l1"', "{'l2'", '{"l2"', "l1 due", "l2 due", "l1 overdue", "l2 overdue", "summary_due")):
            return True
        if "l1_overdue" in s or "l1_package" in s or "l2_package" in s or "l1_source_event_ids" in s:
            return True
    return False


def suppress_same_turn_summary_due(resp):
    """T142 polish: if L1 was just submitted on the 1st turn of this same message,
    do not immediately dump the next 15-turn summary_due package on the 2nd turn."""
    if not isinstance(resp, dict):
        return False
    changed = False
    if "summary_due" in resp:
        resp.pop("summary_due", None)
        changed = True
    duties = resp.get("duties")
    if isinstance(duties, list) and duties:
        kept = [d for d in duties if not _is_summary_duty(d)]
        if len(kept) != len(duties):
            resp["duties"] = kept
            changed = True
    return changed


def defer_summary_on_heavy_slot(resp, slot, step_one=False):
    """Part A (T140 follow-up): on turns 8, 9, 10 defer summary_due and l1_overdue/summary_due duties to turns 1..7."""
    if not isinstance(resp, dict) or not is_heavy_cadence_slot(slot, step_one=step_one):
        return False
    return suppress_same_turn_summary_due(resp)


SECOND_TURN_STRIP_KEYS = (
    "constitution_full",
    "constitution_manifest",
    "profile",
    "profile_strict",
    "profile_digest",
    "project_profile",
    "board",
    "project_map",
    "project_map_text",
    "project_map_skeleton",
    "memory",
    "ctx",
    "facts",
    "facts_seen",
    "facts_note",
    "deep_search_call",
    "cubes",
    "self_check",
    "recalled",
    "while_away",
    "search_options",
    "step_one_context",
)

_SEAL_RE = re.compile(r"🔐?\s*SKV\s*\|\s*#[^\n]*")
_EV_TAG_RE = re.compile(r"\[(?:ev|m\d+)[^\]]*\]", re.I)
_TERM_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9_.:/-]{1,60}")
_STOPWORDS = frozenset({
    # English common
    "about", "after", "again", "already", "always", "another", "answer", "because", "before",
    "being", "between", "check", "checked", "clear", "could", "doing", "every", "first",
    "found", "great", "hello", "maybe", "never", "other", "please", "ready", "really",
    "right", "saved", "should", "since", "still", "thank", "thanks", "their", "there",
    "these", "thing", "think", "those", "today", "under", "update", "updated", "using",
    "where", "which", "while", "would", "write", "written", "works", "working", "fixed",
    "added", "removed", "changed", "based", "current", "details", "looks", "needs",
    # Russian common
    "более", "будет", "будут", "было", "были", "время", "всего", "готово", "давай", "далее",
    "делать", "если", "здесь", "когда", "может", "можно", "нужно", "обновил", "ответ",
    "перед", "понял", "после", "проверил", "просто", "сделал", "сделано", "сейчас", "также",
    "теперь", "только", "хорошо", "чтобы", "вопрос", "задача", "результат", "данные",
})


def extract_new_answer_terms(user_message, answer, max_terms=6):
    """Extract distinctive terms/entities/IDs present in answer but absent from user_message."""
    ans_clean = _EV_TAG_RE.sub(" ", _SEAL_RE.sub(" ", str(answer or ""))).strip()
    if not ans_clean:
        return []
    um_clean = _EV_TAG_RE.sub(" ", _SEAL_RE.sub(" ", str(user_message or ""))).strip()
    um_tokens = [t.strip("._:/-") for t in _TERM_RE.findall(um_clean)]
    um_lower = {t.lower() for t in um_tokens if t}
    um_stems = {t.lower()[:5] for t in um_tokens if len(t) >= 5}

    high, normal = [], []
    seen = set()
    for raw in _TERM_RE.findall(ans_clean):
        tok = raw.strip("._:/-")
        if not tok or len(tok) < 2:
            continue
        low = tok.lower()
        if low in seen or low in _STOPWORDS or low in um_lower:
            continue
        if len(low) >= 5 and low[:5] in um_stems:
            continue
        if tok.isdigit() and len(tok) < 4:
            continue
        has_digit = any(ch.isdigit() for ch in tok)
        has_punct = any(ch in "_.:/-" for ch in tok)
        is_camel_or_acr = (any(ch.isupper() for ch in tok[1:]) or (tok.isupper() and len(tok) >= 2 and tok.isalpha()))
        is_cap_entity = tok[0].isupper() and len(tok) >= 4 and tok[1:].islower()
        if (has_digit and (any(ch.isalpha() for ch in tok) or has_punct or len(tok) >= 4)) or has_punct or is_camel_or_acr:
            seen.add(low)
            high.append(tok)
        elif is_cap_entity:
            seen.add(low)
            high.append(tok)
        elif len(tok) >= 5 and tok.isalpha():
            seen.add(low)
            normal.append(tok)
    return (high + normal)[:max_terms]


def _compact_snippet(text, prefix="", max_len=200):
    snippet_src = _SEAL_RE.sub("", str(text or ""))
    snippet = re.sub(r"\s+", " ", snippet_src).strip()
    if prefix:
        snippet = prefix + snippet
    if len(snippet) > max_len:
        snippet = snippet[: max_len - 3].rstrip() + "..."
    return snippet


def compute_answer_check(user, user_message, answer, own_event_id="", limit=3, db_path=None, chain_id=None):
    """Fast local SQLite lookup returning 0..3 compact {ev, time, fact} hits for new entities in answer.

    Priority tiers (highest first):
      3 = active unexpired TTL notes (board_items kind='note' with expires_at)
      2 = fresh L1 summaries (summary_l1 table or L1 rows in event_metadata)
      1 = recent facts (events_fts / event_metadata)
    """
    terms = extract_new_answer_terms(user_message, answer)
    if not terms:
        return []
    path = db_path
    if not path:
        if not user:
            return []
        try:
            from app.account_memory import account_db_name
            name = account_db_name(str(user))
            if not name:
                return []
            base_dir = os.environ.get("SKV_METADATA_DIR") or "/data/skv/metadata_store"
            path = os.path.join(base_dir, name + ".db")
        except Exception:
            return []
    if not path or not os.path.isfile(path):
        return []

    own_full = str(own_event_id or "").strip()
    own_short = own_full.split("::")[-1] if own_full else ""
    terms_low = [t.lower() for t in terms]
    terms_stems = []
    try:
        from app.search_v2 import stem as _s2_stem
    except Exception:
        _s2_stem = None
    for t in terms_low:
        st_t = _s2_stem(t) if (_s2_stem and len(t) >= 5) else (t[:-1] if len(t) >= 5 else t)
        if len(st_t) >= 4:
            terms_stems.append(st_t)
        else:
            terms_stems.append(t)

    import sqlite3
    scored = []
    seen_eids = set()
    conn = None
    try:
        conn = sqlite3.connect(path, timeout=3)
        ch_clean = str(chain_id or "").strip()
        if ch_clean in ("session",):
            ch_clean = ""
        scope = None
        if ch_clean:
            try:
                from app import memory_lines as _ml
                scope = _ml.chain_scope(conn, None, str(user or ""), ch_clean)
            except Exception:
                scope = None

        # Tier 4: atomic constraints — active profile rules/prohibitions + critical facts (no 180-char cut)
        if user:
            try:
                from app import profile as _pf
                _plines = _pf.all_active_lines(str(user), "", chain_id=ch_clean) or []
                for idx_p, pline in enumerate(_plines):
                    pstr = str(pline or "").strip()
                    if not pstr:
                        continue
                    plow = pstr.lower()
                    hits_n = sum(1 for t, st_t in zip(terms_low, terms_stems) if t in plow or st_t in plow)
                    if hits_n <= 0:
                        continue
                    pm = _PROF_ID.search(pstr)
                    ev_key = ("prof:" + pm.group(1)) if pm else f"prof_{idx_p}"
                    if ev_key in seen_eids:
                        continue
                    seen_eids.add(ev_key)
                    scored.append((4, hits_n, 100000 - idx_p, {
                        "ev": ev_key,
                        "time": "",
                        "tier": "profile",
                        "fact": pstr[:400],
                    }))
            except Exception:
                pass
        try:
            has_em_c = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_metadata'").fetchone())
            if has_em_c and (scope is None or bool(scope["allowed_rowids"])):
                em_cols_c = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
                kind_cond = "lower(coalesce(kind,''))='critical' OR " if "kind" in em_cols_c else ""
                crows = conn.execute(
                    f"SELECT rowid, event_id, coalesce(time_str,''), coalesce(essence,''), coalesce(raw_dialogue,'') "
                    f"FROM event_metadata WHERE {kind_cond}essence LIKE '%CRITICAL:%' OR raw_dialogue LIKE '%CRITICAL:%' "
                    f"ORDER BY rowid DESC LIMIT 80"
                ).fetchall()
                for rowid, eid, time_str, essence, raw_dialogue in crows:
                    if scope is not None and int(rowid) not in scope["allowed_rowids"]:
                        continue
                    eid_s = str(eid or "")
                    short_id = eid_s.split("::")[-1]
                    if not short_id or short_id in seen_eids or (own_full and (eid_s == own_full or short_id == own_short)):
                        continue
                    full_txt = (str(essence or "") + "\n" + str(raw_dialogue or "")).strip()
                    if full_txt.startswith(("[archived]", "[lightweight]")):
                        continue
                    # Extract matching CRITICAL line(s) verbatim without 180-char truncation
                    clines = [ln.strip() for ln in full_txt.splitlines() if ln.strip()]
                    best_ln = ""
                    best_hits = 0
                    for ln in clines:
                        llow = ln.lower()
                        h = sum(1 for t, st_t in zip(terms_low, terms_stems) if t in llow or st_t in llow)
                        if h > best_hits:
                            best_hits = h
                            best_ln = ln
                    if best_hits <= 0:
                        continue
                    seen_eids.add(short_id)
                    seen_eids.add(eid_s)
                    scored.append((4, best_hits, int(rowid or 0), {
                        "ev": short_id,
                        "time": str(time_str or ""),
                        "tier": "critical",
                        "fact": best_ln[:400],
                    }))
        except Exception:
            pass

        # Tier 3: active unexpired TTL notes from board_items
        try:
            has_board = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='board_items'").fetchone())
            if has_board:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(board_items)")}
                if "expires_at" in cols:
                    sel_chain = "coalesce(chain_id, '')" if "chain_id" in cols else "''"
                    sel_pin = "coalesce(pinned, 0)" if "pinned" in cols else "0"
                    bq = (
                        f"SELECT rowid, item_id, coalesce(title,''), coalesce(body,''), coalesce(updated_at,''), "
                        f"coalesce(expires_at,''), {sel_chain} "
                        f"FROM board_items "
                        f"WHERE coalesce(removed,0)=0 AND kind='note' AND {sel_pin}=0 "
                        f"AND coalesce(expires_at,'')!='' "
                        f"AND lower(coalesce(status,'')) NOT IN ('done','parked','cancelled','expired') "
                        f"ORDER BY rowid DESC"
                    )
                    if scope is None:
                        bq += " LIMIT 40"
                    brows = conn.execute(bq).fetchall()
                    is_prim = False
                    if scope is None and ch_clean and user:
                        try:
                            from app.board import is_primary_chain as _is_prim
                            is_prim = _is_prim(str(user), ch_clean)
                        except Exception:
                            is_prim = False
                    try:
                        from app.board import _is_expired as _ttl_expired
                    except Exception:
                        _ttl_expired = None
                    checked_ttl = 0
                    for rowid, iid, title, body, upd, exp, item_ch in brows:
                        if _ttl_expired and _ttl_expired(exp):
                            continue
                        if scope is not None:
                            if not scope["row_visible"](item_ch):
                                continue
                        elif ch_clean:
                            ich = str(item_ch or "").strip()
                            if ich and ich != ch_clean:
                                continue
                            if not ich and not is_prim:
                                continue
                        checked_ttl += 1
                        if checked_ttl > 40:
                            break
                        blob = (title + " " + body).lower()
                        hits_n = sum(1 for t in terms_low if t in blob)
                        if hits_n <= 0:
                            continue
                        ev_key = str(iid or "")
                        if not ev_key or ev_key in seen_eids:
                            continue
                        seen_eids.add(ev_key)
                        text = (title + ": " + body).strip(": ") if title else body
                        scored.append((3, hits_n, int(rowid or 0), {
                            "ev": ev_key,
                            "time": str(upd or exp or ""),
                            "tier": "ttl_note",
                            "fact": _compact_snippet(text, prefix="[ttl_note] ", max_len=360),
                        }))
        except Exception:
            pass

        # Tier 2: fresh L1 summaries from summary_l1
        try:
            has_l1 = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_l1'").fetchone())
            if has_l1:
                l1_cols = {r[1] for r in conn.execute("PRAGMA table_info(summary_l1)")}
                fr_sel = "from_rowid" if "from_rowid" in l1_cols else "NULL"
                to_sel = "to_rowid" if "to_rowid" in l1_cols else "NULL"
                ch_sel = "coalesce(chain_id,'')" if "chain_id" in l1_cols else "''"
                l1_q = (
                    f"SELECT rowid, coalesce(session_id,''), coalesce(topic,''), coalesce(summary_text,''), "
                    f"coalesce(created_at,''), {fr_sel}, {to_sel}, {ch_sel} "
                    f"FROM summary_l1 ORDER BY rowid DESC"
                )
                if scope is None:
                    l1_q += " LIMIT 20"
                l1_rows = conn.execute(l1_q).fetchall()
                checked_l1 = 0
                for rowid, sid, topic, stext, created_at, fr, to, row_ch in l1_rows:
                    if scope is not None and not scope["summary_visible"]("summary_l1", sid, fr, to, row_ch):
                        continue
                    checked_l1 += 1
                    if checked_l1 > 20:
                        break
                    blob = (topic + " " + stext).lower()
                    hits_n = sum(1 for t in terms_low if t in blob)
                    if hits_n <= 0:
                        continue
                    ev_key = "l1_%s" % rowid
                    if ev_key in seen_eids:
                        continue
                    seen_eids.add(ev_key)
                    src_txt = (topic + ": " + stext).strip(": ") if topic else stext
                    scored.append((2, hits_n, int(rowid or 0), {
                        "ev": ev_key,
                        "time": str(created_at or ""),
                        "fact": _compact_snippet(src_txt, prefix="[L1] "),
                    }))
        except Exception:
            pass

        # Tier 1: recent facts from events_fts / event_metadata (L1-kind rows promoted to tier 2)
        rows = []
        has_em = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_metadata'").fetchone())
        if has_em and (scope is None or bool(scope["allowed_rowids"])):
            em_cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
            kind_sel = "coalesce(m.kind,'')" if "kind" in em_cols else "''"
            kind_sel_plain = "coalesce(kind,'')" if "kind" in em_cols else "''"
            sql_lim = 200 if scope is not None else 25
            has_fts = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events_fts'").fetchone())
            if has_fts:
                fts_q = " OR ".join('"' + t.replace('"', "") + '"' for t in terms if t.replace('"', ""))
                if fts_q:
                    try:
                        rows = conn.execute(
                            f"""SELECT m.rowid, m.event_id, m.time_str, m.essence, m.raw_dialogue, {kind_sel}
                               FROM events_fts f
                               JOIN event_metadata m ON m.event_id = f.event_id
                               WHERE events_fts MATCH ?
                               ORDER BY m.rowid DESC
                               LIMIT {sql_lim}""",
                            (fts_q,),
                        ).fetchall()
                        if scope is not None:
                            rows = [r for r in rows if int(r[0]) in scope["allowed_rowids"]][:25]
                    except sqlite3.OperationalError:
                        rows = []
            if not rows:
                clauses = []
                params = []
                for t in terms:
                    clauses.append("(raw_dialogue LIKE ? OR essence LIKE ?)")
                    like = "%" + t + "%"
                    params.extend([like, like])
                if clauses:
                    try:
                        rows = conn.execute(
                            f"SELECT rowid, event_id, time_str, essence, raw_dialogue, {kind_sel_plain} FROM event_metadata WHERE "
                            + " OR ".join(clauses) + f" ORDER BY rowid DESC LIMIT {sql_lim}",
                            params,
                        ).fetchall()
                        if scope is not None:
                            rows = [r for r in rows if int(r[0]) in scope["allowed_rowids"]][:25]
                    except sqlite3.OperationalError:
                        rows = []
        for rowid, eid, time_str, essence, raw_dialogue, row_kind in rows:
            if scope is not None and int(rowid) not in scope["allowed_rowids"]:
                continue
            eid_s = str(eid or "")
            if not eid_s or eid_s in seen_eids:
                continue
            short_id = eid_s.split("::")[-1]
            if own_full and (eid_s == own_full or short_id == own_short):
                continue
            raw_s = str(raw_dialogue or "")
            if raw_s.startswith(("[archived]", "[lightweight]")):
                continue
            blob = (str(essence or "") + " " + raw_s).lower()
            hits_n = sum(1 for t in terms_low if t in blob)
            if hits_n <= 0:
                continue
            seen_eids.add(eid_s)
            rk = str(row_kind or "").strip().lower()
            is_l1_ev = rk == "l1" or short_id.lower().startswith("l1") or str(essence or "").startswith("[L1]")
            tier = 2 if is_l1_ev else 1
            scored.append((tier, hits_n, int(rowid or 0), {
                "ev": short_id,
                "time": str(time_str or ""),
                "fact": _compact_snippet(raw_s or str(essence or "")),
            }))
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [item for _tier, _sc, _rid, item in scored[:min(int(limit or 3), 3)]]


def shape_second_turn(resp, user="", user_message="", answer="", own_event_id="", db_path=None, chain_id=None, strip_context=True):
    """Lightweight 2nd turn (when answer/draft is provided).
    When strip_context=True (genuinely a 2nd turn after a prior 1st turn), strips duplicate heavy context layers.
    When strip_context=False (single-step fallback with no prior 1st turn), keeps full context + seal.
    Never runs answer_check / 3-L1 search on the 2nd turn."""
    if not isinstance(resp, dict) or not str(answer or "").strip():
        return resp
    if strip_context:
        for k in SECOND_TURN_STRIP_KEYS:
            resp.pop(k, None)
    resp["updated"] = bool(resp.get("updated", False))
    if not resp.get("server_time"):
        resp["server_time"] = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    resp.pop("answer_check", None)
    resp.pop("review_needed", None)
    resp.pop("review_reason", None)
    return resp


def pick_cubes(items, proven_n=CUBE_PROVEN, fresh_n=CUBE_FRESH, cap=CUBE_MAX):
    """Up to cap cubes: prefer proven_n proven/high-signal then fresh_n unseen."""
    rows = [x for x in (items or []) if isinstance(x, dict) and (x.get("cube_id") or x.get("id"))]
    proven, fresh, rest = [], [], []
    for row in rows:
        slot = str(row.get("slot") or row.get("note") or row.get("kind") or "").lower()
        trust = str(row.get("trust") or "").lower()
        shown = int(row.get("shown") or 0)
        if trust in ("trusted", "proven") or slot in ("good", "strong", "cover", "culture") or row.get("proven"):
            proven.append(row)
        elif "new" in slot or shown == 0 or row.get("fresh") or slot in ("unseen", "fresh"):
            fresh.append(row)
        else:
            rest.append(row)
    out = []
    seen = set()

    def _add(pool, limit):
        n = 0
        for row in pool:
            cid = str(row.get("cube_id") or row.get("id") or "")
            if not cid or cid in seen:
                continue
            out.append(row)
            seen.add(cid)
            n += 1
            if n >= limit or len(out) >= cap:
                return

    _add(proven, proven_n)
    _add(fresh, fresh_n)
    if len(out) < cap:
        _add(rest + proven + fresh, cap - len(out))
    return out[:cap]


def cap_facts(facts, n=FACT_N, keep=None):
    """Keep ~n memories; never drop ids listed in keep."""
    rows = [f for f in (facts or []) if isinstance(f, dict)]
    keep = {str(x) for x in (keep or []) if x}
    if not keep:
        return rows[:n]
    pinned = []
    rest = []
    have = set()
    for f in rows:
        ev = str(f.get("ev") or f.get("event_id") or "")
        tail = ev.split("::")[-1]
        if ev in keep or tail in keep:
            if ev not in have:
                pinned.append(f)
                have.add(ev)
        else:
            rest.append(f)
    room = max(0, n - len(pinned))
    return pinned + rest[:room]


def birthday_match(text, today):
    """True when the text is a yearly reminder whose date is today."""
    if not text or not _BDAY.search(text):
        return False
    try:
        from app.on_this_day import dates_in
    except Exception:
        return False
    today = today or date.today()
    if not isinstance(today, date):
        try:
            today = date.fromisoformat(str(today)[:10])
        except Exception:
            return False
    for _y, mo, d in dates_in(text) or []:
        if mo == today.month and d == today.day:
            return True
    return False


def birthday_ids(facts, today):
    out = []
    for f in facts or []:
        if not isinstance(f, dict):
            continue
        if birthday_match(str(f.get("fact") or ""), today):
            ev = str(f.get("ev") or f.get("event_id") or "")
            if ev:
                out.append(ev)
    return out


def estimate_tokens(obj):
    try:
        from app.turn_diet17 import estimate_tokens as _est
        if isinstance(obj, str):
            return _est(obj)
        return _est(json.dumps(obj, ensure_ascii=False, default=str))
    except Exception:
        raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
        return len(raw) / 4.0


def apply_token_cap(resp, step_one=False, normal=TOKEN_NORMAL, step=TOKEN_STEP_ONE):
    """Trim droppable fields until the payload is within budget. JSON and protected fields stay intact."""
    if not isinstance(resp, dict):
        return resp
    cap = float(step if step_one else normal)
    if estimate_tokens(resp) <= cap + 1.0:
        resp["layer_tokens"] = round(estimate_tokens(resp), 2)
        resp["layer_mode"] = "step_one" if step_one else "normal"
        return resp
    facts = list(resp.get("facts") or [])
    while facts and estimate_tokens(resp) > cap + 1.0:
        # Keep birthday / critical rows if possible.
        drop_i = None
        for i in range(len(facts) - 1, -1, -1):
            f = facts[i]
            text = str((f or {}).get("fact") or "") if isinstance(f, dict) else str(f)
            if "[critical]" in text.lower() or _BDAY.search(text):
                continue
            drop_i = i
            break
        if drop_i is None:
            drop_i = len(facts) - 1
        facts.pop(drop_i)
        resp["facts"] = facts
    cubes = list(resp.get("cubes") or [])
    while len(cubes) > 1 and estimate_tokens(resp) > cap + 1.0:
        cubes.pop()
        resp["cubes"] = cubes
    for key in _TRIM_KEYS:
        if estimate_tokens(resp) <= cap + 1.0:
            break
        if key in resp and key not in PROTECTED:
            resp.pop(key, None)
    if estimate_tokens(resp) > cap + 1.0 and isinstance(resp.get("profile"), list) and len(resp["profile"]) > 2:
        resp["profile"] = resp["profile"][:2]
    if estimate_tokens(resp) > cap + 1.0 and isinstance(resp.get("board"), dict):
        lines = list(resp["board"].get("lines") or [])
        while lines and estimate_tokens(resp) > cap + 1.0:
            lines.pop()
            resp["board"] = dict(resp["board"], lines=lines)
    # Last resort: clip long string fields except protected (never mid-word).
    if estimate_tokens(resp) > cap + 1.0:
        for k, v in list(resp.items()):
            if k in PROTECTED or not isinstance(v, str) or len(v) < 80:
                continue
            lo, hi = 40, len(v)
            best = _clip_word_boundary(v, 40)
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = _clip_word_boundary(v, mid)
                resp[k] = cand
                if estimate_tokens(resp) <= cap + 1.0:
                    best = cand
                    lo = mid + 1
                else:
                    hi = mid - 1
            resp[k] = best
            if estimate_tokens(resp) <= cap + 1.0:
                break
    resp["layer_tokens"] = round(estimate_tokens(resp), 2)
    resp["layer_mode"] = "step_one" if step_one else "normal"
    return resp


def _fetch_birthday_facts(db, user, today, chain_id="", events_db=""):
    """Load matching today's birthday/anniversary events from user's shelf (fail-soft)."""
    if not db or not user:
        return []
    ch = str(chain_id or "").strip()
    scope_allowed = None
    if ch and ch != "session":
        try:
            from app import memory_lines as _ml
            p = str(events_db or "").strip()
            if not p:
                from app.memory_v2 import db_path as _mdb
                p = _mdb(user) or ""
            evc = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(p), uri=True, timeout=3) if (p and os.path.isfile(p)) else None
            try:
                sc = _ml.chain_scope(evc, None, user, ch)
            finally:
                if evc is not None:
                    evc.close()
            if sc is not None and not sc.get("is_primary"):
                scope_allowed = set()
                for eid in (sc.get("allowed_event_ids") or set()):
                    s = str(eid or "").strip()
                    if s:
                        scope_allowed.add(s)
                        if "::" in s:
                            scope_allowed.add(s.split("::")[-1].strip())
        except Exception:
            scope_allowed = set()
    try:
        from app import on_this_day as _otd
        hits = _otd.for_date(db, user, today) or []
    except Exception:
        return []
    out = []
    for h in hits:
        if not isinstance(h, dict):
            continue
        text = str(h.get("fact") or h.get("summary") or h.get("essence") or "")
        if not birthday_match(text, today):
            continue
        ev = str(h.get("ev") or h.get("event_id") or "")
        if not ev:
            continue
        if scope_allowed is not None:
            bare = ev.split("::")[-1].strip() if "::" in ev else ev
            if ev not in scope_allowed and bare not in scope_allowed:
                continue
        out.append({
            "ev": ev,
            "time": str(h.get("time") or h.get("time_str") or ""),
            "fact": text,
        })
    return out


def apply_payload(resp, ctx=None):
    """Cap facts/cubes, merge birthdays, optionally mark step_one, then token-cap."""
    if not isinstance(resp, dict):
        return resp
    ctx = ctx or {}
    step_one = bool(ctx.get("step_one") or ctx.get("compressed") or ctx.get("first") or ctx.get("context_reset"))
    today = ctx.get("today") or date.today()
    chain_id = str(ctx.get("chain") or ctx.get("chain_id") or "").strip()
    is_secondary = False
    if chain_id and chain_id != "session":
        try:
            from app import memory_lines as _ml_ap
            _sc_ap = _ml_ap.chain_scope(None, None, ctx.get("user") or "", chain_id)
            if _sc_ap is not None:
                is_secondary = not bool(_sc_ap.get("is_primary"))
        except Exception:
            is_secondary = chain_id not in ("main", "основная")
    facts = list(resp.get("facts") or [])
    extra = list(ctx.get("birthday_facts") or [])
    if not extra and ctx.get("db") and ctx.get("user"):
        extra = _fetch_birthday_facts(
            ctx.get("db"), ctx.get("user"), today,
            chain_id=chain_id, events_db=ctx.get("events_db") or "",
        )
    keep = birthday_ids(facts + extra, today)
    merged = []
    seen = set()
    for f in extra + facts:
        if not isinstance(f, dict):
            continue
        ev = str(f.get("ev") or f.get("event_id") or "")
        if ev and ev in seen:
            continue
        if ev:
            seen.add(ev)
        merged.append(f)
    resp["facts"] = cap_facts(merged, n=FACT_N, keep=keep)
    if "cubes" in resp:
        resp["cubes"] = pick_cubes(resp.get("cubes"))
    try:
        from app import project_map as _pm
        uid = ctx.get("user") or ""
        raw_proj = str(resp.get("active_project") or "").strip()
        proj = raw_proj or ("" if is_secondary else "inbox")
        if uid and proj and "project_map" not in resp:
            line = _pm.turn_indicator_uid(uid, proj)
            if line:
                resp["project_map"] = line
    except Exception:
        pass
    project_due = bool(ctx.get("project_due"))
    if step_one or project_due:
        try:
            from app import project_map as _pm
            uid = ctx.get("user") or ""
            raw_proj = str(resp.get("active_project") or "").strip()
            proj = raw_proj or ("" if is_secondary else "inbox")
            if uid and proj and "project_map_skeleton" not in resp:
                sk = _pm.skeleton_uid(uid, proj)
                if sk:
                    resp["project_map_skeleton"] = sk
        except Exception:
            pass
    if step_one:
        resp["step_one"] = True
        try:
            from app import step_one_pack as _s1p
            _s1p.attach_step_one(resp, ctx)
        except Exception:
            pass
        _has_s1_const = bool(
            isinstance(resp.get("step_one_context"), dict)
            and isinstance(resp["step_one_context"].get("constitution"), dict)
            and resp["step_one_context"]["constitution"].get("rules")
        )
        if not _has_s1_const and not resp.get("constitution_full"):
            try:
                from app.memory_v2 import constitution_compact
                text = constitution_compact() or ""
                if text:
                    resp["constitution_full"] = text
            except Exception:
                pass
    polish_json(resp)
    return apply_token_cap(resp, step_one=step_one)


_PROF_ID = re.compile(r"\[prof:([a-z0-9_]+)\]", re.I)
_HIT_META = re.compile(r"^\s*★?\s*\[m\d+\s+ev:[^\]]+\]\s*", re.I)
_HIT_TOKS = re.compile(r"[a-zа-яё0-9]{3,}", re.I)


def _hit_text(hit):
    if isinstance(hit, dict):
        raw = str(hit.get("text") or hit.get("fact") or hit.get("summary") or hit.get("voice") or "")
    else:
        raw = str(hit or "")
    return _HIT_META.sub("", raw).strip()


def _hit_starred(hit):
    if isinstance(hit, dict):
        return bool(hit.get("star") or hit.get("starred")) or str(hit.get("text") or "").lstrip().startswith("★")
    return str(hit or "").lstrip().startswith("★")


def _jacc(a, b):
    ta = set(_HIT_TOKS.findall((a or "").lower()))
    tb = set(_HIT_TOKS.findall((b or "").lower()))
    if len(ta) < 6 or len(tb) < 6:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def _is_empty_inbox_board(b):
    """True when `b` is an empty list/dict or an inbox folder_view with no open items."""
    if b is None or b == [] or b == {}:
        return True
    if isinstance(b, list):
        return len(b) == 0
    if isinstance(b, dict):
        proj = str(b.get("project") or "inbox").strip().lower()
        if proj != "inbox":
            return False
        if (b.get("map") or "").strip() or (b.get("connections") or "").strip():
            return False
        lines = b.get("lines") or []
        if not isinstance(lines, list) or not lines:
            return True
        meta_prefixes = ("other_projects:", "archive:", "map_review:")
        return all(
            not str(ln or "").strip() or str(ln or "").strip().lower().startswith(meta_prefixes)
            for ln in lines
        )
    return False


def _strip_map_from_view(view, map_id="", map_text="", has_top_map=False):
    """Remove duplicate map text from a folder_view dict (`map` and `[MAP_...] ...` in `lines`)."""
    if not isinstance(view, dict):
        return view
    v = dict(view)
    v_map_id = str(map_id or v.get("map_id") or "").strip()
    v_map_text = str(v.get("map") or "").strip()
    prefix = ("[%s]" % v_map_id) if v_map_id else ""
    if has_top_map:
        v.pop("map", None)
    if (has_top_map or v_map_text) and isinstance(v.get("lines"), list):
        new_lines = []
        for ln in v["lines"]:
            s = str(ln or "").strip()
            if prefix and s.startswith(prefix):
                continue
            if map_text and len(map_text) >= 24 and map_text[:60] in s:
                continue
            new_lines.append(ln)
        v["lines"] = new_lines
    return v


def dedup_project_map(resp):
    """Ensure full project map text appears once (not repeated in project_map_text + view.map + view.lines)."""
    if not isinstance(resp, dict):
        return resp
    pmt = resp.get("project_map_text")
    map_id = ""
    map_text = ""
    map_proj = ""
    if isinstance(pmt, dict):
        map_id = str(pmt.get("id") or "").strip()
        map_text = str(pmt.get("text") or "").strip()
        map_proj = str(pmt.get("project") or "").strip().lower()
    elif isinstance(pmt, str) and pmt.strip():
        map_text = pmt.strip()
    has_top_map = bool(map_text)

    for key in ("project_view", "board"):
        v = resp.get(key)
        if isinstance(v, dict):
            vp = str(v.get("project") or "").strip().lower()
            same_proj = (not map_proj) or (not vp) or (vp == map_proj)
            resp[key] = _strip_map_from_view(
                v,
                map_id=map_id if same_proj else "",
                map_text=map_text if same_proj else "",
                has_top_map=has_top_map and same_proj,
            )
    s1 = resp.get("step_one_context")
    if isinstance(s1, dict) and isinstance(s1.get("board"), dict):
        vp = str(s1["board"].get("project") or "").strip().lower()
        same_proj = (not map_proj) or (not vp) or (vp == map_proj)
        s1["board"] = _strip_map_from_view(
            s1["board"],
            map_id=map_id if same_proj else "",
            map_text=map_text if same_proj else "",
            has_top_map=has_top_map and same_proj,
        )
    return resp


def polish_json(resp):
    """Live-turn JSON cleanups: profile dupes, stale board list, map dedup, empty inbox board, near-dup hits."""
    if not isinstance(resp, dict):
        return resp
    proj = resp.get("project_profile") or []
    prof = resp.get("profile")
    if isinstance(proj, list) and isinstance(prof, list) and proj and prof:
        taken = set()
        for line in proj:
            taken.update(_PROF_ID.findall(str(line)))
        if taken:
            kept = []
            for line in prof:
                ids = _PROF_ID.findall(str(line))
                if ids and all(i in taken for i in ids):
                    continue
                kept.append(line)
            resp["profile"] = kept
            prof = kept
    # Deduplicate identical rule strings in profile and between profile & profile_strict.
    if isinstance(prof, list) and prof:
        seen_p = set()
        uniq_p = []
        for line in prof:
            key = str(line).strip()
            if key and key in seen_p:
                continue
            if key:
                seen_p.add(key)
            uniq_p.append(line)
        resp["profile"] = uniq_p
        prof = uniq_p
    pstrict = resp.get("profile_strict")
    if isinstance(pstrict, list):
        prof_norm = {str(x).strip() for x in (prof or []) if str(x).strip()} if isinstance(prof, list) else set()
        seen_s = set()
        uniq_s = []
        for line in pstrict:
            key = str(line).strip()
            if not key or key in prof_norm or key in seen_s:
                continue
            seen_s.add(key)
            uniq_s.append(line)
        if uniq_s:
            resp["profile_strict"] = uniq_s
        else:
            resp.pop("profile_strict", None)
    # Drop empty inbox board when active_project is set and project_view is included.
    active_proj = str(resp.get("active_project") or "").strip().lower()
    if active_proj and active_proj != "inbox" and isinstance(resp.get("project_view"), dict) and resp.get("project_view"):
        if "board" in resp and _is_empty_inbox_board(resp.get("board")):
            resp.pop("board", None)
    # Deduplicate project map text across project_map_text, project_view.map, and project_view.lines.
    dedup_project_map(resp)
    if (
        resp.get("board_unchanged") is True
        and isinstance(resp.get("board"), list)
        and not resp.get("board_error")
        and not resp.get("board_note_blocked")
    ):
        resp.pop("board", None)
    mem = resp.get("memory")
    if isinstance(mem, dict) and isinstance(mem.get("hits"), list):
        hits = mem["hits"]
        orig_len = len(hits)
        kept = []
        texts = []
        for hit in hits:
            t = _hit_text(hit)
            dup_idx = -1
            for idx, prev in enumerate(texts):
                if _jacc(t, prev) >= 0.85:
                    dup_idx = idx
                    break
            if dup_idx >= 0:
                if _hit_starred(hit) and not _hit_starred(kept[dup_idx]):
                    kept[dup_idx] = hit
                    texts[dup_idx] = t
                continue
            kept.append(hit)
            texts.append(t)
        mem["hits"] = kept
        if "shown" in mem:
            mem["shown"] = len(kept)
        if mem.get("pool") == orig_len:
            mem["pool"] = len(kept)
    return resp
