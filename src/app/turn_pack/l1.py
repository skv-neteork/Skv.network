"""L1 cover and copy-error helpers. Bodies moved unchanged from turn_pack.py."""
from __future__ import annotations


def _pull_core():
    from . import core as _core
    g = globals()
    for key, val in vars(_core).items():
        if key.startswith("__"):
            continue
        g[key] = val


_pull_core()
del _pull_core

def l1_cover_decision(summary_text, named_rowids, head_rowid, same_turn_rowids):
    """Whether this L1 moves the watermark to the current head.

    A valid summary covers the just-stored event and earlier rows in this
    turn (recap included), not only the ids the agent managed to paste.
    An empty summary, or one with no named row and no same-turn row, does
    not move the watermark and says why.
    """
    text = " ".join(str(summary_text or "").split())
    named = []
    for x in named_rowids or []:
        try:
            named.append(int(x))
        except (TypeError, ValueError):
            continue
    same = []
    for x in same_turn_rowids or []:
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if n:
            same.append(n)
    try:
        head = int(head_rowid or 0)
    except (TypeError, ValueError):
        head = 0
    if not text:
        return {"ok": False, "to_rowid": None, "from_rowid": None, "error": "l1_summary is empty"}
    if not named and not same:
        return {"ok": False, "to_rowid": None, "from_rowid": None, "error": "l1_summary was not tied to a stored event"}
    if not head:
        return {"ok": False, "to_rowid": None, "from_rowid": None, "error": "l1_summary was not tied to a stored event"}
    if named:
        lo = min(named)
        hi = max(named)
        # FIFO backlog batch: if >= 10 newer turns remain after this batch, advance to_rowid
        # only to max(named) so the remaining uncovered turns stay queued chronologically.
        to_r = hi if (head - hi) >= 10 else head
        return {"ok": True, "to_rowid": to_r, "from_rowid": lo, "error": ""}
    return {"ok": True, "to_rowid": head, "from_rowid": min(same), "error": ""}


def l1_cover_rowids(conn, explicit_ids, user_id, frozen_ids, chain_id=None, exclude_session_id=None):
    """Rowids for an L1 cover.

    A non-empty explicit id list is used as given. Zero resolved rows stay empty.
    An empty explicit list uses the frozen set, then the active FIFO uncovered L1 batch.
    """
    def rows_for(ids):
        norm = []
        for raw in ids or []:
            s = str(raw or "").strip()
            if not s:
                continue
            if "::" not in s and user_id:
                s = str(user_id) + "::" + s.replace("ev:", "")
            norm.append(s)
        if not norm:
            return []
        q = "SELECT rowid FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(norm))
        return [r[0] for r in conn.execute(q, norm).fetchall()]

    if isinstance(explicit_ids, str):
        explicit = [x.strip() for x in explicit_ids.replace(",", " ").split() if x.strip()]
    else:
        explicit = [str(x).strip() for x in (explicit_ids or []) if str(x or "").strip()]
    if explicit:
        return rows_for(explicit)
    if isinstance(frozen_ids, str):
        frozen = [x.strip() for x in frozen_ids.replace(",", " ").split() if x.strip()]
    else:
        frozen = [str(x).strip() for x in (frozen_ids or []) if str(x or "").strip()]
    found = rows_for(frozen) if frozen else []
    if found:
        return found
    try:
        from app.summary_package import L1_MAX_TURNS, find_uncovered_l1_rows
        uncovered = find_uncovered_l1_rows(conn, chain_id=chain_id, user_id=user_id)
        if uncovered:
            return [int(r[0]) for r in uncovered[: int(L1_MAX_TURNS)]]
    except Exception:
        pass
    try:
        if exclude_session_id:
            to = conn.execute(
                "SELECT MAX(to_rowid) FROM summary_l1 WHERE session_id != ?",
                (exclude_session_id,),
            ).fetchone()
        else:
            to = conn.execute("SELECT MAX(to_rowid) FROM summary_l1").fetchone()
        watermark = int(to[0] or 0) if to else 0
    except Exception:
        watermark = 0
    return [r[0] for r in conn.execute(
        "SELECT rowid FROM event_metadata WHERE rowid>? ORDER BY rowid", (watermark,)
    ).fetchall()]


def apply_l1_cover(conn, summary_text, named_rowids, same_turn_rowids, session_id, head=None):
    """Write summary_l1.to_rowid on conn when the summary covers this head. No /data/skv path."""
    if head is None:
        row = conn.execute("SELECT MAX(rowid) FROM event_metadata").fetchone()
        head = row[0] if row and row[0] else 0
    decision = l1_cover_decision(summary_text, named_rowids, head, same_turn_rowids)
    if decision.get("ok") and session_id:
        conn.execute(
            "UPDATE summary_l1 SET from_rowid=?, to_rowid=? WHERE session_id=?",
            (decision["from_rowid"], decision["to_rowid"], session_id),
        )
    return decision


def copy_l1_error(resp, saved):
    """A rejected L1 or L2 stays visible on the turn reply."""
    if isinstance(resp, dict) and isinstance(saved, dict):
        if saved.get("l1_error"):
            resp["l1_error"] = saved["l1_error"]
        if saved.get("l2_error") and not resp.get("l2_error"):
            resp["l2_error"] = saved["l2_error"]
    return resp


