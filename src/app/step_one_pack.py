"""T143 Part 1: Full Step 1 (`compressed=true` / `layer_mode="step_one"`) context package
without chronological overlap across Raw -> L1 -> L2 tiers.

Boundary rules (zero overlap):
  1. Tier 1 (raw_turns): last 10 dialogue turns on this chain, chronological order.
     - raw_min_rowid = min(rowid) of the 10 raw turns.
     - raw_min_time  = min(normalized timestamp) of the 10 raw turns.
     - raw_event_ids = set of short event_ids of the 10 raw turns.
  2. Tier 2 (l1_summaries): last 10 L1 summaries STRICTLY BEFORE Tier 1:
     - Excluded if any L1 source_event_id is in raw_event_ids.
     - If to_rowid is known (stored on summary_l1 or resolved from source_event_ids):
       requires to_rowid < raw_min_rowid (and from_rowid < raw_min_rowid when present).
     - Else (no rowid range available): requires normalized end timestamp < raw_min_time.
     - Returned in chronological order (oldest -> newest).
     - l2_upper_rowid = min(min(l1.from_rowid or l1.to_rowid), raw_min_rowid).
     - l2_upper_time  = min(earliest L1 timestamp, raw_min_time).
  3. Tier 3 (l2_summaries): last 5 L2 summaries STRICTLY BEFORE Tier 2 AND Tier 1:
     - Excluded if any L2 source_event_id intersects (raw_event_ids | l1_event_ids).
     - If to_rowid is known: requires to_rowid < l2_upper_rowid
       (and from_rowid < l2_upper_rowid when present).
     - Else: requires normalized period_to / created_at < l2_upper_time.
     - Returned in chronological order (oldest -> newest).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time

_SEAL_LINE_RE = re.compile(r"\n?🔐?\s*SKV\s*\|\s*#[^\n]*")
_EXCLUDED_KINDS = frozenset({"doc", "docs", "document", "code", "log", "file"})
_SENT_END_RE = re.compile(r"[.!?;]\s+")


def _short_eid(eid):
    s = str(eid or "").strip()
    if not s:
        return ""
    return s.split("::")[-1]


def _norm_ts(ts):
    """Normalize ISO / SQLite timestamp to comparable 'YYYY-MM-DD HH:MM:SS'."""
    s = str(ts or "").strip()
    if not s:
        return ""
    s = s.replace("T", " ").replace("Z", "")
    # Strip fractional seconds or timezone offset if present
    if "." in s:
        s = s.split(".", 1)[0]
    if "+" in s[10:]:
        s = s[:10] + s[10:].split("+", 1)[0]
    s = s.strip()
    if len(s) == 10:
        return s + " 00:00:00"
    if len(s) == 16:
        return s + ":00"
    return s[:19]


def clean_clip(text, max_chars=240):
    """Clip text cleanly at a sentence or word boundary to avoid ugly mid-word cuts."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s or len(s) <= max_chars:
        return s
    window = s[: max_chars - 1]
    # Prefer cutting at the last sentence boundary if it preserves >= 55% of budget
    min_sent = int(max_chars * 0.55)
    best_sent = -1
    for m in _SENT_END_RE.finditer(window):
        if m.end() >= min_sent:
            best_sent = m.end()
    if best_sent > 0:
        return window[:best_sent].rstrip()
    # Otherwise cut at the last word boundary
    sp = window.rfind(" ")
    if sp >= int(max_chars * 0.5):
        return window[:sp].rstrip(" ,;:-") + "…"
    return window.rstrip() + "…"


def parse_qa(raw_dialogue, essence=""):
    """Extract concise (q, a) pair from raw_dialogue, stripping SKV seals."""
    raw = _SEAL_LINE_RE.sub("", str(raw_dialogue or "")).strip()
    if not raw:
        return clean_clip(essence, 220), ""
    # Common SKV formats: "User: ...\nAssistant: ..." or "Q: ...\nA: ..."
    m = re.search(r"(?is)^\s*(?:user|u|q)\s*:\s*(.*?)(?:\n+\s*(?:assistant|ai|agent|bot|a)\s*:\s*(.*))?$", raw)
    if m:
        q = clean_clip(m.group(1) or "", 220)
        a = clean_clip(m.group(2) or "", 260)
        return q, a
    parts = [p.strip() for p in raw.split("\n") if p.strip()]
    if len(parts) >= 2:
        return clean_clip(parts[0], 220), clean_clip(" ".join(parts[1:]), 260)
    return clean_clip(raw, 260), ""


def _table_cols(conn, table):
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()


def _extract_source_ids(summary_json):
    """Parse source_event_ids / event_ids from summary_json if present."""
    if not summary_json:
        return []
    raw = summary_json
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, dict):
        return []
    ids = raw.get("source_event_ids") or raw.get("event_ids") or []
    if isinstance(ids, str):
        ids = [x for x in re.split(r"[,\s]+", ids) if x]
    if not isinstance(ids, (list, tuple)):
        return []
    out = []
    seen = set()
    for x in ids:
        sx = _short_eid(x)
        if sx and sx not in seen:
            seen.add(sx)
            out.append(sx)
    return out


def _resolve_event_rowids(conn, short_ids):
    """Map short event_ids -> rowid in event_metadata (best effort)."""
    if not short_ids:
        return {}
    out = {}
    try:
        rows = conn.execute("SELECT rowid, event_id, time_str FROM event_metadata").fetchall()
    except Exception:
        return out
    want = set(short_ids)
    for rid, eid, ts in rows:
        se = _short_eid(eid)
        if se in want:
            out[se] = (int(rid), _norm_ts(ts))
    return out


def _chain_filter_sql(cols, chain_id, user=""):
    """Build optional chain_id SQL predicate when event_metadata carries chain_id."""
    ch = str(chain_id or "").strip()
    if not ch or ch == "session" or "chain_id" not in cols:
        return "", ()
    is_prim = False
    if user:
        try:
            from app import board as _bd
            is_prim = bool(_bd.is_primary_chain(user, ch))
        except Exception:
            is_prim = False
    if is_prim:
        return " AND (chain_id = ? OR chain_id IS NULL OR chain_id = '')", (ch,)
    return " AND chain_id = ?", (ch,)


def build_non_overlapping_tiers(conn, user="", chain_id="", raw_limit=10, l1_limit=10, l2_limit=5):
    """Build strictly non-overlapping Raw (10) -> L1 (10) -> L2 (5) tiers in chronological order."""
    bounds = {
        "raw_min_rowid": None,
        "raw_max_rowid": None,
        "raw_min_time": "",
        "l1_min_rowid": None,
        "l1_max_rowid": None,
        "l1_min_time": "",
        "l2_upper_rowid": None,
        "l2_upper_time": "",
        "l2_max_rowid": None,
        "excluded_l1_overlap": 0,
        "excluded_l2_overlap": 0,
    }
    if conn is None:
        return [], [], [], bounds

    scope = None
    ch = str(chain_id or "").strip()
    if ch and ch != "session":
        try:
            from app import memory_lines as _ml
            scope = _ml.chain_scope(conn, None, user, ch)
        except Exception:
            scope = None
    allowed_rids = scope["allowed_rowids"] if scope is not None else None

    # ── Tier 1: Last `raw_limit` raw turns on this chain ──
    raw_turns = []
    ev_cols = _table_cols(conn, "event_metadata")
    if ev_cols:
        kind_col = "kind" if "kind" in ev_cols else "''"
        ess_col = "essence" if "essence" in ev_cols else "''"
        ts_col = "time_str" if "time_str" in ev_cols else "''"
        raw_col = "raw_dialogue" if "raw_dialogue" in ev_cols else "''"
        if allowed_rids is not None:
            sql = (
                f"SELECT rowid, event_id, {ts_col}, {raw_col}, {kind_col}, {ess_col} "
                f"FROM event_metadata WHERE ({raw_col} IS NOT NULL AND {raw_col} != '') "
                f"ORDER BY rowid DESC"
            )
            rows = [r for r in conn.execute(sql).fetchall() if int(r[0]) in allowed_rids][: max(raw_limit * 4, 40)]
        else:
            ch_sql, ch_params = _chain_filter_sql(ev_cols, chain_id, user=user)
            sql = (
                f"SELECT rowid, event_id, {ts_col}, {raw_col}, {kind_col}, {ess_col} "
                f"FROM event_metadata WHERE ({raw_col} IS NOT NULL AND {raw_col} != '')"
                f"{ch_sql} ORDER BY rowid DESC LIMIT ?"
            )
            rows = conn.execute(sql, (*ch_params, max(raw_limit * 4, 40))).fetchall()
        picked = []
        for rid, eid, ts, raw, kind, ess in rows:
            if (kind or "dialogue").strip().lower() in _EXCLUDED_KINDS:
                continue
            if str(raw or "").startswith("[archived]"):
                continue
            q, a = parse_qa(raw, ess)
            if not q and not a:
                continue
            entry = {
                "rowid": int(rid),
                "event_id": _short_eid(eid),
                "time": _norm_ts(ts),
                "q": q,
            }
            if a:
                entry["a"] = a
            picked.append(entry)
            if len(picked) >= raw_limit:
                break
        # Chronological order (oldest -> newest)
        picked.reverse()
        raw_turns = picked

    raw_event_ids = {r["event_id"] for r in raw_turns if r.get("event_id")}
    raw_min_rowid = min((r["rowid"] for r in raw_turns), default=None)
    raw_max_rowid = max((r["rowid"] for r in raw_turns), default=None)
    raw_times = [r["time"] for r in raw_turns if r.get("time")]
    raw_min_time = min(raw_times) if raw_times else ""
    bounds["raw_min_rowid"] = raw_min_rowid
    bounds["raw_max_rowid"] = raw_max_rowid
    bounds["raw_min_time"] = raw_min_time

    # ── Tier 2: Last `l1_limit` L1 summaries STRICTLY BEFORE Tier 1 ──
    l1_summaries = []
    l1_event_ids = set()
    l1_cols = _table_cols(conn, "summary_l1")
    if l1_cols:
        fr_col = "from_rowid" if "from_rowid" in l1_cols else "NULL"
        to_col = "to_rowid" if "to_rowid" in l1_cols else "NULL"
        sj_col = "summary_json" if "summary_json" in l1_cols else "NULL"
        cr_col = "created_at" if "created_at" in l1_cols else "''"
        top_col = "topic" if "topic" in l1_cols else "''"
        l1_ch_col = "chain_id" if "chain_id" in l1_cols else "''"
        l1_rows = conn.execute(
            f"SELECT rowid, session_id, {top_col}, summary_text, {sj_col}, {fr_col}, {to_col}, {cr_col}, {l1_ch_col} "
            f"FROM summary_l1 ORDER BY COALESCE({to_col}, 0) DESC, {cr_col} DESC, rowid DESC LIMIT 200"
        ).fetchall()

        # Pre-resolve source_event_ids for rows lacking to_rowid
        missing_src_ids = []
        parsed_rows = []
        for row in l1_rows:
            l1_rid, sid, topic, text, sjson, fr, to, created, rch = row
            if scope is not None and not scope["summary_visible"]("l1", sid, fr, to, rch):
                continue
            src_ids = _extract_source_ids(sjson)
            if to is None and src_ids:
                missing_src_ids.extend(src_ids)
            parsed_rows.append((l1_rid, sid, topic, text, sjson, fr, to, created, src_ids))
        resolved_map = _resolve_event_rowids(conn, missing_src_ids) if missing_src_ids else {}

        # Also map rowid -> time_str for L1 start timestamps when building B2
        ev_time_by_rid = {}
        if ev_cols:
            try:
                for rid, ts in conn.execute("SELECT rowid, time_str FROM event_metadata").fetchall():
                    ev_time_by_rid[int(rid)] = _norm_ts(ts)
            except Exception:
                pass

        picked_l1 = []
        for l1_rid, sid, topic, text, sjson, fr, to, created, src_ids in parsed_rows:
            if not str(text or "").strip():
                continue
            # Resolve rowid bounds from source_event_ids if to_rowid is NULL
            eff_fr = int(fr) if fr is not None else None
            eff_to = int(to) if to is not None else None
            if eff_to is None and src_ids:
                rids = [resolved_map[x][0] for x in src_ids if x in resolved_map]
                if rids:
                    eff_fr = min(rids)
                    eff_to = max(rids)

            # 1) Overlap check by source_event_ids
            if raw_event_ids and src_ids and (set(src_ids) & raw_event_ids):
                bounds["excluded_l1_overlap"] += 1
                continue

            # 2) Overlap check by rowid range (authoritative when known)
            if raw_min_rowid is not None:
                if eff_to is not None:
                    if eff_to >= raw_min_rowid:
                        bounds["excluded_l1_overlap"] += 1
                        continue
                    if eff_fr is not None and eff_fr >= raw_min_rowid:
                        bounds["excluded_l1_overlap"] += 1
                        continue
                else:
                    # 3) Fallback overlap check by timestamp when no rowid range exists
                    l1_ts = _norm_ts(created)
                    if not raw_min_time or not l1_ts or l1_ts >= raw_min_time:
                        bounds["excluded_l1_overlap"] += 1
                        continue

            start_ts = ev_time_by_rid.get(eff_fr, "") if eff_fr is not None else _norm_ts(created)
            end_ts = ev_time_by_rid.get(eff_to, "") if eff_to is not None else _norm_ts(created)
            item = {
                "session_id": str(sid or ""),
                "topic": clean_clip(topic or "", 80),
                "summary": clean_clip(text or "", 280),
                "from_rowid": eff_fr,
                "to_rowid": eff_to,
                "created_at": _norm_ts(created),
                "_start_time": start_ts or _norm_ts(created),
                "_end_time": end_ts or _norm_ts(created),
            }
            if src_ids:
                item["source_event_ids"] = src_ids
            picked_l1.append(item)

        picked_l1.sort(key=lambda x: (x["to_rowid"] if x["to_rowid"] is not None else -1, x["created_at"]), reverse=True)
        picked_l1 = picked_l1[:l1_limit]
        picked_l1.reverse()
        l1_summaries = picked_l1
        for it in l1_summaries:
            for se in it.get("source_event_ids") or []:
                l1_event_ids.add(se)

    # Compute Boundary B2 (strictly before both L1 and Raw)
    l1_rowids = [
        (it["from_rowid"] if it["from_rowid"] is not None else it["to_rowid"])
        for it in l1_summaries
        if (it["from_rowid"] is not None or it["to_rowid"] is not None)
    ]
    l1_to_rowids = [it["to_rowid"] for it in l1_summaries if it["to_rowid"] is not None]
    l1_min_rowid = min(l1_rowids) if l1_rowids else None
    l1_max_rowid = max(l1_to_rowids) if l1_to_rowids else None
    l1_start_times = [it.get("_start_time") for it in l1_summaries if it.get("_start_time")]
    l1_min_time = min(l1_start_times) if l1_start_times else ""

    upper_rowids = [x for x in (l1_min_rowid, raw_min_rowid) if x is not None]
    l2_upper_rowid = min(upper_rowids) if upper_rowids else None
    upper_times = [t for t in (l1_min_time, raw_min_time) if t]
    l2_upper_time = min(upper_times) if upper_times else ""

    bounds["l1_min_rowid"] = l1_min_rowid
    bounds["l1_max_rowid"] = l1_max_rowid
    bounds["l1_min_time"] = l1_min_time
    bounds["l2_upper_rowid"] = l2_upper_rowid
    bounds["l2_upper_time"] = l2_upper_time

    # Strip internal timing helpers from public L1 dicts
    for it in l1_summaries:
        it.pop("_start_time", None)
        it.pop("_end_time", None)

    # ── Tier 3: Last `l2_limit` L2 summaries STRICTLY BEFORE Tier 2 & Tier 1 ──
    l2_summaries = []
    l2_cols = _table_cols(conn, "summary_l2_blocks")
    if l2_cols:
        pf_col = "period_from" if "period_from" in l2_cols else "''"
        pt_col = "period_to" if "period_to" in l2_cols else "''"
        fr_col = "from_rowid" if "from_rowid" in l2_cols else "NULL"
        to_col = "to_rowid" if "to_rowid" in l2_cols else "NULL"
        src_col = "source" if "source" in l2_cols else "'agent'"
        cr_col = "created_at" if "created_at" in l2_cols else "''"
        pk_col = "period_key" if "period_key" in l2_cols else "''"
        l2_ch_col = "chain_id" if "chain_id" in l2_cols else "''"
        l2_rows = conn.execute(
            f"SELECT id, {src_col}, {pf_col}, {pt_col}, {fr_col}, {to_col}, text, {cr_col}, {pk_col}, {l2_ch_col} "
            f"FROM summary_l2_blocks "
            f"WHERE {src_col} != 'legacy_summary_l2' "
            f"ORDER BY COALESCE({to_col}, 0) DESC, {pt_col} DESC, id DESC LIMIT 120"
        ).fetchall()

        picked_l2 = []
        for bid, src, pf, pt, fr, to, text, created, pkey, rch in l2_rows:
            if scope is not None and not scope["summary_visible"]("l2", f"{src or ''}:{pkey or ''}", fr, to, rch):
                continue
            if not str(text or "").strip():
                continue
            eff_fr = int(fr) if fr is not None else None
            eff_to = int(to) if to is not None else None
            end_ts = _norm_ts(pt) or _norm_ts(created)

            if l2_upper_rowid is not None:
                if eff_to is not None:
                    if eff_to >= l2_upper_rowid:
                        bounds["excluded_l2_overlap"] += 1
                        continue
                    if eff_fr is not None and eff_fr >= l2_upper_rowid:
                        bounds["excluded_l2_overlap"] += 1
                        continue
                else:
                    if not l2_upper_time or not end_ts or end_ts >= l2_upper_time:
                        bounds["excluded_l2_overlap"] += 1
                        continue
            elif l2_upper_time:
                if not end_ts or end_ts >= l2_upper_time:
                    bounds["excluded_l2_overlap"] += 1
                    continue

            period = f"{(pf or '')[:10]}..{(pt or '')[:10]}".strip(".")
            picked_l2.append({
                "id": int(bid),
                "source": str(src or ""),
                "period": period,
                "from_rowid": eff_fr,
                "to_rowid": eff_to,
                "text": clean_clip(text or "", 320),
            })
            if len(picked_l2) >= l2_limit:
                break

        picked_l2.reverse()
        l2_summaries = picked_l2
        l2_to_rowids = [it["to_rowid"] for it in l2_summaries if it["to_rowid"] is not None]
        bounds["l2_max_rowid"] = max(l2_to_rowids) if l2_to_rowids else None

    return raw_turns, l1_summaries, l2_summaries, bounds


def build_constitution_info(chain_id=""):
    """Constitution + technical info: version, hash, key rules, heartbeat manifest."""
    info = {
        "version": "0",
        "hash": "",
        "ver": "",
        "rules": "",
        "heartbeat": "",
        "layer_mode": "step_one",
        "server_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if chain_id:
        info["chain_id"] = str(chain_id)
    try:
        from app import const_bind as _cb
        reg = _cb.registry() or {}
        info["version"] = str(reg.get("v") or "0")
        info["hash"] = str(reg.get("hash") or "")
        info["ver"] = str(reg.get("ver") or "")
        info["heartbeat"] = _cb.manifest_text(reg) or ""
    except Exception:
        pass
    try:
        from app.memory_v2 import constitution_compact
        info["rules"] = constitution_compact() or ""
    except Exception:
        pass
    return info


def clean_profile_lines(lines, max_line_chars=220):
    """Return cleaned, deduplicated profile lines without ugly mid-sentence trimming."""
    out = []
    seen = set()
    for ln in lines or []:
        s = clean_clip(str(ln or ""), max_line_chars)
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _open_events_conn(user, events_db=""):
    path = str(events_db or "").strip()
    if not path and user:
        try:
            from app import shelves as _sh
            cand = os.path.join(_sh.BASE_DIR, _sh._name(user) + ".db")
            if os.path.isfile(cand):
                path = cand
        except Exception:
            path = ""
    if not path or not os.path.isfile(path):
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except Exception:
        try:
            return sqlite3.connect(path, timeout=5)
        except Exception:
            return None


def build_step_one_package(user, resp=None, chain_id="", active_project="", events_db="", now=None):
    """Assemble the complete 7-part post-compression Step 1 context package."""
    resp = resp if isinstance(resp, dict) else {}
    proj = str(active_project or resp.get("active_project") or "inbox").strip().lower() or "inbox"

    # 1, 2, 3: Non-overlapping Raw (10) -> L1 (10) -> L2 (5)
    conn = _open_events_conn(user, events_db=events_db)
    try:
        raw_turns, l1_summaries, l2_summaries, bounds = build_non_overlapping_tiers(
            conn, user=user, chain_id=chain_id, raw_limit=10, l1_limit=10, l2_limit=5
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # 4: Constitution + technical info
    constitution = build_constitution_info(chain_id=chain_id)

    # 5: Board (open tasks + active project folder view + other projects summary)
    board_view = resp.get("board")
    if not board_view and user:
        try:
            from app import board as _bd
            if _bd.shelf_exists(user):
                board_view = _bd.folder_view(user, proj, compact=False, chain_id=chain_id or None, now=now)
        except Exception:
            board_view = None

    # 6: Profile (cleaned/compact list of user rules & facts)
    raw_profile = resp.get("profile")
    if not raw_profile and user:
        try:
            from app import profile as _pf
            raw_profile = _pf.all_active_lines(user, proj, chain_id=chain_id)
        except Exception:
            raw_profile = []
    cleaned_profile = clean_profile_lines(raw_profile if isinstance(raw_profile, list) else [])

    # 7: Active project summary / map
    proj_folder = resp.get("project_folder") or ""
    proj_map = resp.get("project_map") or ""
    proj_skeleton = resp.get("project_map_skeleton") or ""
    proj_profile = resp.get("project_profile") or []
    if user:
        if not proj_folder:
            try:
                from app import board as _bd
                if _bd.shelf_exists(user):
                    proj_folder = _bd.project_folder_line(user, proj, chain_id=chain_id or None)
            except Exception:
                pass
        if not proj_map or not proj_skeleton:
            try:
                from app import project_map as _pm
                if not proj_map:
                    proj_map = _pm.turn_indicator_uid(user, proj) or ""
                if not proj_skeleton:
                    proj_skeleton = _pm.skeleton_uid(user, proj) or ""
            except Exception:
                pass
        if not proj_profile:
            try:
                from app import profile as _pf
                proj_profile = _pf.project_lines(user, proj, chain_id=chain_id) or []
            except Exception:
                pass

    active_project_summary = {
        "slug": proj,
        "folder": proj_folder,
        "map": proj_map,
        "map_skeleton": proj_skeleton,
        "profile": clean_profile_lines(proj_profile),
    }

    return {
        "raw_turns": raw_turns,
        "l1_summaries": l1_summaries,
        "l2_summaries": l2_summaries,
        "bounds": bounds,
        "constitution": constitution,
        "board": board_view if board_view is not None else {},
        "profile": cleaned_profile,
        "active_project": active_project_summary,
    }


def attach_step_one(resp, ctx=None):
    """Attach full Step 1 package to `resp` when `step_one` is active."""
    if not isinstance(resp, dict):
        return resp
    ctx = ctx or {}
    user = str(ctx.get("user") or "").strip()
    chain_id = str(ctx.get("chain") or ctx.get("chain_id") or "").strip()
    events_db = str(ctx.get("events_db") or "").strip()
    active_project = str(ctx.get("active_project") or resp.get("active_project") or "").strip()
    pkg = build_step_one_package(
        user=user,
        resp=resp,
        chain_id=chain_id,
        active_project=active_project,
        events_db=events_db,
        now=ctx.get("now"),
    )
    resp["step_one_context"] = pkg
    if pkg.get("profile") and not resp.get("profile"):
        resp["profile"] = pkg["profile"]
    elif isinstance(resp.get("profile"), list) and pkg.get("profile"):
        resp["profile"] = pkg["profile"]
    if pkg.get("board") and not resp.get("board"):
        resp["board"] = pkg["board"]
    if pkg.get("constitution", {}).get("rules") and not resp.get("constitution_full"):
        resp["constitution_full"] = pkg["constitution"]["rules"]
    try:
        from app.turn_layer import dedup_project_map as _dedup_pm
        _dedup_pm(resp)
    except Exception:
        pass
    return resp
