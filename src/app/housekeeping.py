"""T143 Part 2: Periodic Housekeeping Duty ("уборка") for profile, board, and project folder.

Low-noise, rare guidance:
  - Silent when all thresholds are healthy.
  - Triggers only when:
      * Profile active entries > 25 (or once per L2 cycle).
      * Board / active project folder open notes >= 8 (of 10 cap).
      * Any open task or note untouched for > 14 days.
      * Inbox has > 5 old notes (> 7 days untouched).
  - Cooldown (`COOLDOWN_TURNS = 20`) prevents consecutive-turn spam once acknowledged
    with `duty="cleanup_ok"` / `duty="clean_ok"` or cleaned.
  - Surfaces 3-5 concrete oldest/stale candidates (ID, area, title, age_days).
"""
from __future__ import annotations

import datetime as _dt
import time

PROFILE_ENTRY_THRESHOLD = 25
BOARD_NOTES_THRESHOLD = 8
STALE_ITEM_DAYS = 14
INBOX_OLD_NOTES_THRESHOLD = 5
INBOX_OLD_DAYS = 7
COOLDOWN_TURNS = 20
CANDIDATE_MIN = 3
CANDIDATE_MAX = 5

ACK_DUTIES = frozenset({"cleanup_ok", "clean_ok", "housekeeping_ok"})


def is_ack_duty(duty):
    return str(duty or "").strip().lower() in ACK_DUTIES


def _now_ts(now=None):
    if now is None:
        return time.time()
    if isinstance(now, (int, float)):
        return float(now)
    if isinstance(now, _dt.datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=_dt.timezone.utc).timestamp()
        return now.timestamp()
    return _parse_ts(str(now)) or time.time()


def _parse_ts(ts):
    s = str(ts or "").strip()
    if not s:
        return None
    s = s.replace("T", " ").replace("Z", "")
    if "." in s:
        s = s.split(".", 1)[0]
    if "+" in s[10:]:
        s = s[:10] + s[10:].split("+", 1)[0]
    s = s.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = _dt.datetime.strptime(s[: len(fmt) + 2].strip(), fmt)
            return dt.replace(tzinfo=_dt.timezone.utc).timestamp()
        except Exception:
            continue
    return None


def _age_days(ts, now_ts):
    t = _parse_ts(ts)
    if t is None:
        return 0.0
    return max(0.0, (now_ts - t) / 86400.0)


def _short_title(text, limit=72):
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    sp = s[: limit - 1].rfind(" ")
    if sp >= limit // 2:
        return s[:sp].rstrip(" ,;:-") + "…"
    return s[: limit - 1].rstrip() + "…"


def _inspect_board(user, active_project="", chain_id="", now_ts=None):
    """Inspect open board items for housekeeping triggers and oldest/stale candidates."""
    out = {
        "triggers": [],
        "candidates": [],
        "all_open_candidates": [],
        "open_notes_active": 0,
        "stale_count": 0,
        "inbox_old_notes": 0,
    }
    if not user:
        return out
    try:
        from app import board as _bd
        if not _bd.shelf_exists(user):
            return out
        rows = _bd.items(user, include_closed=False, chain_id=chain_id or None) or []
    except Exception:
        return out

    ap = str(active_project or "").strip().lower()
    folder_note_counts = {}
    inbox_old = []
    stale_items = []
    all_cands = []

    for it in rows:
        if not isinstance(it, dict):
            continue
        if int(it.get("pinned") or 0):
            continue
        kind = str(it.get("kind") or "").strip().lower()
        if kind not in ("task", "note", "resource"):
            continue
        status = str(it.get("status") or "").strip().lower()
        if status in ("done", "cancelled", "parked"):
            continue
        proj = str(it.get("project") or "inbox").strip().lower() or "inbox"
        ts = it.get("updated_at") or it.get("created_at") or ""
        age = _age_days(ts, now_ts)
        cand = {
            "id": str(it.get("item_id") or ""),
            "area": "board",
            "kind": kind,
            "project": proj,
            "title": _short_title(it.get("title") or it.get("body") or ""),
            "age_days": round(age, 1),
        }
        if not cand["id"]:
            continue
        all_cands.append(cand)
        if kind == "note":
            folder_note_counts[proj] = folder_note_counts.get(proj, 0) + 1
            if proj == "inbox" and age > INBOX_OLD_DAYS:
                inbox_old.append(cand)
        if age > STALE_ITEM_DAYS:
            stale_items.append(cand)

    # Check triggers
    active_notes = folder_note_counts.get(ap, 0) if ap else 0
    max_folder = ""
    max_folder_n = 0
    for proj, cnt in folder_note_counts.items():
        if cnt > max_folder_n:
            max_folder, max_folder_n = proj, cnt

    out["open_notes_active"] = active_notes if ap else max_folder_n
    out["stale_count"] = len(stale_items)
    out["inbox_old_notes"] = len(inbox_old)

    triggered_cands = []
    if (ap and active_notes >= BOARD_NOTES_THRESHOLD) or max_folder_n >= BOARD_NOTES_THRESHOLD:
        target_proj = ap if (ap and active_notes >= BOARD_NOTES_THRESHOLD) else max_folder
        target_n = active_notes if target_proj == ap else max_folder_n
        out["triggers"].append(f"board_notes_near_cap:{target_proj}({target_n}/10)")
        triggered_cands.extend(
            c for c in all_cands if c["kind"] == "note" and c["project"] == target_proj
        )
    if stale_items:
        out["triggers"].append(f"stale_board_items:{len(stale_items)}(>{STALE_ITEM_DAYS}d)")
        triggered_cands.extend(stale_items)
    if len(inbox_old) > INBOX_OLD_NOTES_THRESHOLD:
        out["triggers"].append(f"inbox_old_notes:{len(inbox_old)}(>{INBOX_OLD_DAYS}d)")
        triggered_cands.extend(inbox_old)

    triggered_cands.sort(key=lambda c: (-c["age_days"], c["id"]))
    all_cands.sort(key=lambda c: (-c["age_days"], c["id"]))
    out["candidates"] = triggered_cands
    out["all_open_candidates"] = all_cands
    return out


def _inspect_profile(user, l2_cycle=False, now_ts=None):
    """Inspect active profile rows for housekeeping triggers and oldest candidates."""
    out = {
        "triggers": [],
        "candidates": [],
        "active_count": 0,
    }
    if not user:
        return out
    try:
        from app import profile as _pf
        if not _pf.enabled(user):
            return out
        c = _pf._db(user)
        try:
            rows = c.execute(
                "SELECT id, kind, scope, text, updated_at, created_at, author "
                "FROM profile_rows WHERE status='active'"
            ).fetchall()
        finally:
            c.close()
    except Exception:
        return out

    out["active_count"] = len(rows)
    if len(rows) <= PROFILE_ENTRY_THRESHOLD and not l2_cycle:
        return out

    if len(rows) > PROFILE_ENTRY_THRESHOLD:
        out["triggers"].append(f"profile_entries:{len(rows)}(>{PROFILE_ENTRY_THRESHOLD})")
    if l2_cycle and rows:
        out["triggers"].append("profile_l2_cycle")

    cands = []
    for pid, kind, scope, text, upd, cr, author in rows:
        age = _age_days(upd or cr or "", now_ts)
        cands.append({
            "id": "prof:" + str(pid),
            "area": "profile",
            "kind": str(kind or "rule"),
            "project": str(scope or "global"),
            "title": _short_title(text or ""),
            "age_days": round(age, 1),
            "_unconfirmed": 1 if author == "server_fallback" else 0,
        })
    # Prioritize unconfirmed & oldest entries
    cands.sort(key=lambda x: (-x["_unconfirmed"], -x["age_days"], x["id"]))
    for c in cands:
        c.pop("_unconfirmed", None)
    out["candidates"] = cands
    return out


def handle_ack(duty, state, turn_no=0, cooldown_turns=COOLDOWN_TURNS, now=None):
    """Process fast-exit ack (`cleanup_ok` / `clean_ok`), setting cooldown on session state."""
    if not is_ack_duty(duty):
        return False
    if isinstance(state, dict):
        state["housekeeping_cooldown_until"] = int(turn_no or 0) + int(cooldown_turns or COOLDOWN_TURNS)
        state["housekeeping_last_ack_at"] = round(_now_ts(now), 2)
    return True


def evaluate(
    user,
    active_project="",
    chain_id="",
    state=None,
    turn_no=0,
    l2_cycle=False,
    now=None,
    cooldown_turns=COOLDOWN_TURNS,
):
    """Evaluate housekeeping triggers; returns a low-noise duty dict or None."""
    if not user:
        return None
    st = state if isinstance(state, dict) else {}
    cur_turn = int(turn_no or 0)
    cd_until = int(st.get("housekeeping_cooldown_until") or 0)
    if cd_until and cur_turn < cd_until:
        return None

    now_ts = _now_ts(now)
    b_info = _inspect_board(user, active_project=active_project, chain_id=chain_id, now_ts=now_ts)
    p_info = _inspect_profile(user, l2_cycle=l2_cycle, now_ts=now_ts)

    triggers = list(b_info["triggers"]) + list(p_info["triggers"])
    if not triggers:
        return None

    # Deduplicate and pick 3-5 oldest/stale candidates across triggered areas
    picked = []
    seen = set()
    pool = list(b_info["candidates"]) + list(p_info["candidates"])
    pool.sort(key=lambda c: (-c.get("age_days", 0.0), c.get("id", "")))
    for cand in pool:
        key = (cand.get("area"), cand.get("id"))
        if key in seen:
            continue
        seen.add(key)
        picked.append(cand)
        if len(picked) >= CANDIDATE_MAX:
            break

    # If triggered by 1-2 stale items, backfill from oldest open board items up to CANDIDATE_MIN
    if len(picked) < CANDIDATE_MIN:
        for cand in b_info["all_open_candidates"]:
            key = (cand.get("area"), cand.get("id"))
            if key in seen:
                continue
            seen.add(key)
            picked.append(cand)
            if len(picked) >= CANDIDATE_MIN:
                break

    cand_preview = ", ".join(
        f"{c['id']} ({c['title'][:36]}, {int(c['age_days'])}d)" for c in picked[:CANDIDATE_MAX]
    )
    return {
        "id": "housekeeping",
        "kind": "housekeeping",
        "priority": "low",
        "triggers": triggers,
        "summary": (
            f"Housekeeping check ({', '.join(triggers)}): review oldest/stale items — "
            f"close, merge, or move? Candidates: {cand_preview}"
        ),
        "candidates": picked,
        "do": (
            'board(action="cleanup", ops=[{"op":"done|cancel|park|remove|merge|move","id":"..."}]) '
            'or profile=[{"op":"retract|merge",...}] '
            'or turn(duty="cleanup_ok", duty_reason="reviewed, all still relevant")'
        ),
        "nothing_exit": 'turn(duty="cleanup_ok", duty_reason="reviewed, all still relevant")',
        "cooldown_turns": int(cooldown_turns or COOLDOWN_TURNS),
    }
